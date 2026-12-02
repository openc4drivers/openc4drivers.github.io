"""Convert the RTF that drivers bundle as documentation into simple HTML.

Handles what TextEdit, WordPad and hand-written RTF produce: paragraphs, bold,
italic, underline, monospace fonts, indented lists and escaped characters.
Pictures, tables and fields fall back to their text.
"""
from __future__ import annotations

import html
import re

_TOKEN = re.compile(r"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\(.)|([{}])|(\r\n|\n|\r)|([^\\{}\r\n]+)",
                    re.S)
_SKIP = {"fonttbl", "colortbl", "stylesheet", "info", "pict", "object", "header", "footer",
         "headerl", "headerr", "footerl", "footerr", "listtable", "listoverridetable",
         "expandedcolortbl", "themedata", "colorschememapping", "latentstyles", "datastore",
         "xmlnstbl", "rsidtbl", "generator", "listtext", "pntext", "pntxtb", "pntxta", "fldinst"}


class _State:
    def __init__(self, **kw):
        self.b = kw.get("b", False)
        self.i = kw.get("i", False)
        self.u = kw.get("u", False)
        self.f = kw.get("f", 0)
        self.fs = kw.get("fs", 24)
        self.skip = kw.get("skip", False)
        self.uc = kw.get("uc", 1)

    def copy(self):
        return _State(**vars(self))


def rtf_to_html(rtf: str) -> str:
    fonts_mono: set[int] = set()
    # font table: \fN ... \fmodern or a Courier/Mono name
    m = re.search(r"\{\\fonttbl(.*?)\}\s*(?:\{\\colortbl|\{\\\*|\\)", rtf, re.S)
    if m:
        for fm in re.finditer(r"\\f(\d+)([^;]*);", m.group(1)):
            if re.search(r"\\fmodern|courier|mono|consol|menlo", fm.group(2), re.I):
                fonts_mono.add(int(fm.group(1)))

    paras: list[dict] = []
    runs: list[tuple] = []
    para = {"li": 0, "fi": 0}
    st = _State()
    stack: list[_State] = []
    skip_chars = 0
    group_start = False

    def emit(text: str):
        nonlocal skip_chars
        if st.skip or not text:
            return
        if skip_chars:
            drop = min(skip_chars, len(text))
            text, skip_chars = text[drop:], skip_chars - drop
            if not text:
                return
        runs.append((text, st.b, st.i, st.u, st.f in fonts_mono, st.fs))

    def end_para():
        nonlocal runs
        paras.append({"runs": runs, **para})
        runs = []

    for t in _TOKEN.finditer(rtf):
        word, arg, hexch, sym, brace, newline, text = t.groups()
        if brace == "{":
            stack.append(st.copy())
            group_start = True
            continue
        if brace == "}":
            st = stack.pop() if stack else st
            group_start = False
            continue
        if newline is not None:
            group_start = False
            continue
        if text is not None:
            emit(text)
            group_start = False
            continue
        if hexch is not None:
            emit(bytes([int(hexch, 16)]).decode("cp1252", "replace"))
            continue
        if sym is not None:
            if sym == "*" and group_start:
                st.skip = True
            elif sym in "\\{}":
                emit(sym)
            elif sym == "~":
                emit("\u00a0")
            elif sym == "_":
                emit("\u2011")
            elif sym in "\n\r":       # backslash-newline is a paragraph break
                end_para()
            group_start = False
            continue
        n = int(arg) if arg is not None else None
        if word in _SKIP:
            st.skip = True
        elif word == "par" or word == "sect":
            end_para()
        elif word == "pard":
            para = {"li": 0, "fi": 0}
        elif word == "li":
            para["li"] = n or 0
        elif word == "fi":
            para["fi"] = n or 0
        elif word == "line":
            emit("\n")
        elif word == "tab":
            emit("\t")
        elif word == "b":
            st.b = n != 0
        elif word == "i":
            st.i = n != 0
        elif word in ("ul", "uld", "uldb"):
            st.u = n != 0
        elif word == "ulnone":
            st.u = False
        elif word == "plain":
            st.b = st.i = st.u = False
        elif word == "f":
            st.f = n or 0
        elif word == "fs":
            st.fs = n or 24
        elif word == "uc":
            st.uc = n or 0
        elif word == "u" and n is not None:
            emit(chr(n % 65536))
            skip_chars = st.uc
        elif word in ("emdash", "endash", "bullet", "lquote", "rquote", "ldblquote", "rdblquote"):
            emit({"emdash": "\u2014", "endash": "\u2013", "bullet": "\u2022", "lquote": "\u2018",
                  "rquote": "\u2019", "ldblquote": "\u201c", "rdblquote": "\u201d"}[word])
        group_start = False
    if runs:
        end_para()
    return _render(paras)


def _render(paras: list[dict]) -> str:
    out: list[str] = []
    in_list = False
    body_fs = 24
    sizes = [r[5] for p in paras for r in p["runs"] if r[0].strip()]
    if sizes:
        body_fs = max(set(sizes), key=sizes.count)

    for p in paras:
        runs = [r for r in p["runs"] if r[0]]
        text = "".join(r[0] for r in runs).strip()
        is_item = p["li"] > 0 and p["fi"] < 0
        bullet = re.match(r"^\s*([-*\u2022\u25cf\u25e6])\s+", text)
        if text and (is_item or bullet):
            if not in_list:
                out.append("<ul>")
                in_list = True
            body = _runs_html(runs)
            if bullet:
                body = re.sub(r"^\s*[-*\u2022\u25cf\u25e6]\s+", "", body, count=1)
            out.append(f"<li>{body}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if not text:
            continue
        visible = [r for r in runs if r[0].strip()]
        all_bold = visible and all(r[1] for r in visible)
        big = visible and max(r[5] for r in visible) > body_fs + 4
        if (all_bold or big) and len(text) < 90:
            tag = "h2" if big else "h3"
            out.append(f"<{tag}>{html.escape(text)}</{tag}>")
        else:
            out.append(f"<p>{_runs_html(runs)}</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


def _runs_html(runs) -> str:
    parts = []
    for text, b, i, u, mono, _fs in runs:
        s = html.escape(text).replace("\n", "<br>").replace("\t", "&emsp;")
        if mono:
            s = f"<code>{s}</code>"
        if u:
            s = f"<u>{s}</u>"
        if i:
            s = f"<em>{s}</em>"
        if b:
            s = f"<strong>{s}</strong>"
        parts.append(s)
    joined = "".join(parts).strip()
    return re.sub(r"</(strong|em|code|u)><\1>", "", joined)

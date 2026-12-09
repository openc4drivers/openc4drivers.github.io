#!/usr/bin/env python3
"""Markdown preview of what the site will list for some registry entries, from data/index.json
(run tools/sync.py on the same entries first). Used for the pull request comment."""
from __future__ import annotations

import argparse
import html
import json
import re
from pathlib import Path

from build_site import cat_name, device_types, human_size

ROOT = Path(__file__).resolve().parent.parent
MAX = 60000  # GitHub comments stop at 65536 characters


def keys_for(files: list[str]) -> list[str]:
    """registry/<a>/<b>.yml and registry/<a>/<b>/<file> both name the entry <a>/<b>."""
    out = []
    for f in files:
        p = Path(f).parts
        if len(p) >= 3 and p[0] == "registry":
            k = f"{p[1]}/{Path(p[2]).stem if len(p) == 3 else p[2]}"
            if k not in out:
                out.append(k)
    return out


def text(s: str | None, n: int = 280) -> str:
    t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()
    return (t[:n].rstrip() + "…") if len(t) > n else t


def cell(s) -> str:
    return str(s if s not in (None, "", []) else "–").replace("|", "\\|").replace("\n", " ")


def day(s: str | None) -> str:
    return (s or "")[:10] or "–"


def docs(d: dict) -> str:
    doc = d.get("doc") or {}
    kinds = (["web app"] if doc.get("app") else []) + (["HTML"] if doc.get("html") else []) \
        + ([f["kind"] for f in doc.get("files", [])])
    return ", ".join(kinds) or "none"


def icon(d: dict) -> str:
    if not d.get("icon"):
        return "author picture"
    return {"c4z": "from the .c4z", "registry": "entry's logo"}.get(d.get("icon_source"), d.get("icon_source") or "yes")


def driver_details(d: dict) -> list[str]:
    v0 = d["versions"][0]
    rows = [
        ("File", f"`{d['filename']}` ({human_size(v0.get('size'))})"),
        ("Manufacturer / model", " / ".join(x for x in (d.get("manufacturer"), d.get("model")) if x) or None),
        ("Creator in driver.xml", d.get("creator")),
        ("Driver type", ", ".join(x for x in (d.get("driver_type"), d.get("control")) if x) or None),
        ("Proxies", ", ".join(f"`{p}`" for p in d.get("proxies", [])) or None),
        ("Capabilities", ", ".join(d.get("capabilities", [])[:12]) or None),
        ("Icon", icon(d)),
        ("Docs", docs(d)),
        ("Encrypted", "yes" if d.get("encrypted") else "no"),
        ("Contents", f"{d.get('files', '–')} files, {d.get('lua_files', '–')} Lua, {human_size(d.get('unzipped_bytes'))} unzipped"
         if d.get("files") else None),
        ("Requires", ", ".join(d.get("requires", [])) or None),
        ("Works with", ", ".join(d.get("works_with", [])) or None),
        ("Same file name as", ", ".join(d.get("same_filename", [])) or None),
        ("sha256", f"`{v0['sha256']}`" if v0.get("sha256") else None),
    ]
    out = ["| | |", "|---|---|"] + [f"| {k} | {cell(v)} |" for k, v in rows if v]
    if d.get("unread"):
        out.append(f"\n⚠️ Listed without reading the file: {d['unread']}")
    for i in d.get("issues", []):
        out.append(f"\n⚠️ {i}")
    vs = d["versions"]
    out += ["", f"**{len(vs)} version{'s' if len(vs) != 1 else ''}**", "",
            "| Tag | Published | driver.xml | Channel | Download | Also attached |", "|---|---|---|---|---|---|"]
    for v in vs[:15]:
        dl = f"[{human_size(v.get('size'))}]({v['url']})" if v.get("url") else "no longer offered"
        extras = ", ".join(x["name"] for x in v.get("extras", [])) or "–"
        out.append(f"| {cell(v.get('tag'))} | {day(v.get('published'))} | {cell(v.get('driver_version'))} | "
                   f"{cell(v.get('channel'))} | {dl} | {cell(extras)} |")
    if len(vs) > 15:
        out.append(f"| … {len(vs) - 15} more | | | | | |")
    notes = text(v0.get("notes_html"), 600)
    if notes:
        out += ["", f"Newest release notes: {notes}"]
    return out


def repo_section(r: dict, drivers: list[dict], problems: list[str]) -> list[str]:
    title = r["repo"] if r.get("source") == "github" else r.get("name") or r["repo"]
    out = [f"#### [{title}]({r.get('url') or r.get('homepage') or '#'})"]
    if r.get("description"):
        out.append(f"> {text(r['description'], 400)}")
    facts = [
        {"github": "GitHub releases", "web": "download links", "upload": "uploaded files",
         "catalog": "a site catalog"}.get(r.get("source"), r.get("source")),
        f"license {r['license']}" if r.get("license") else "no license detected",
        f"{r['stars']} star{'s' if r['stars'] != 1 else ''}" if r.get("source") == "github" else None,
        f"{r['releases']} releases, latest {r.get('latest_tag')}" if r.get("releases") else None,
        "README found" if r.get("readme") else "no README",
        "own logo" if r.get("logo") else None,
        "categories: " + ", ".join(cat_name(c) for c in r.get("categories", [])),
        f"grouped under `{r['group']}`" if isinstance(r.get("group"), str) else ("grouped" if r.get("group") else None),
        "archived" if r.get("archived") else None,
    ]
    out += ["", " · ".join(f for f in facts if f), ""]
    for p in problems:
        out.append(f"⚠️ {p}")
    if not drivers:
        out.append("No drivers would be listed.")
        return out
    out += ["", "| Driver | File | Version | Published | Device type | Icon | Docs |", "|---|---|---|---|---|---|---|"]
    for d in drivers:
        v0 = d["versions"][0]
        types = ", ".join(t["label"] for t in device_types(d.get("proxies", []))) or "–"
        name = d.get("name") or d["id"]
        out.append(f"| {cell(name)}{' (renamed since)' if d.get('retired') else ''} | `{d['filename']}` | "
                   f"{cell(v0.get('tag'))} (driver.xml {cell(d.get('version'))}) | {day(v0.get('published'))} | "
                   f"{types} | {icon(d)} | {docs(d)} |")
    for d in drivers:
        out += ["", f"<details><summary>{html.escape(d.get('name') or d['id'])} — everything read from <code>{html.escape(d['filename'])}</code></summary>", ""]
        out += driver_details(d)
        out += ["", "</details>"]
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("files", nargs="*", help="changed files under registry/")
    ap.add_argument("--run", help="link to the workflow run, for the site preview")
    a = ap.parse_args()
    ix = json.loads((ROOT / "data" / "index.json").read_text())
    keys = keys_for(a.files)
    out = ["", "### Preview: what the site will list", ""]
    shown = 0
    for k in keys:
        entry_files = [r for r in ix["repos"].values() if r.get("entry", "").startswith(f"registry/{k}")]
        if not entry_files and not (ROOT / "registry" / f"{k}.yml").exists() and not (ROOT / "registry" / k).is_dir():
            out.append(f"`{k}` is removed: its drivers leave the site at the next sync.")
            continue
        if not entry_files:
            out.append(f"`{k}`: nothing could be read, so nothing would be listed.")
            continue
        for r in entry_files:
            ds = [d for d in ix["drivers"] if d["repo"] == r["repo"]]
            probs = [p.split(": ", 1)[-1] for p in ix.get("problems", []) if p.startswith(r["repo"] + ":")]
            out += repo_section(r, ds, probs) + [""]
            shown += len(ds)
    if a.run and shown:
        out.append(f"Download `site-preview` from [the check run]({a.run}#artifacts) and open `index.html` to browse these pages as they'll look.")
    md = "\n".join(out) + "\n"
    if len(md) > MAX:
        md = md[:MAX] + "\n\n…cut short; the full preview is in the run's summary.\n"
    print(md)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Check a driver repository for the registry, from an issue form or an entry file.

  intake.py add      --issue-env BODY_VAR       (Add a driver issues, GitHub or elsewhere)
  intake.py check    registry/owner/repo.yml... (pull requests)
  intake.py write-entry --entry-env ENTRY_VAR   (write the YAML the add check produced)

Writes a Markdown report to --report and sets `ok` (and `entry`) in $GITHUB_OUTPUT.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sync  # noqa: E402

ROOT = sync.ROOT
REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
GLOB_RE = re.compile(r"^[A-Za-z0-9._*?\[\]-]{1,100}\.c4z$")
TAG_RE = re.compile(r"^[A-Za-z0-9._/+-]{1,100}$")
CATEGORIES = {
    "Lighting": "lighting", "Audio & video": "av", "Climate": "climate", "Security": "security",
    "Sensors": "sensors", "Integration": "integration", "Utility": "utility", "Power": "power",
    "Navigator UI": "ui", "Cameras": "cameras", "I/O modules": "io", "Shades": "shades",
    "Home Assistant": "home-assistant",
}
ENTRY_KEYS = {"repo", "categories", "drivers", "requires", "channels", "logo", "group"}
RULE_KEYS = {"asset", "works_with", "requires", "logo"}
# entries for drivers hosted outside GitHub: fixed https links to .c4z files
WEB_KEYS = {"name", "author", "author_url", "homepage", "description", "readme", "issues", "source",
            "license", "categories", "drivers", "requires", "logo", "group"}
WEB_RULE_KEYS = {"url", "file", "works_with", "requires", "logo"}
# entries for drivers uploaded to the registry: registry/<author>/<name>/entry.yml beside the files
UPLOAD_KEYS = WEB_KEYS
CATALOG_KEYS = {"catalog", "page", "author", "author_url", "homepage", "description", "issues", "source",
                "license", "logo", "categories", "category_map", "overrides", "skip", "group"}
UPLOAD_RULE_KEYS = {"file", "works_with", "requires", "logo"}
UPLOAD_FILES = {"entry.yml", "README.md"}
MAX_UPLOAD = 25 * 1024 * 1024
URL_RE = re.compile(r"^https://[^\s\"'<>]{1,400}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,60}$")
PUBLISHED_INDEX = os.environ.get("REGISTRY_INDEX_URL", "https://openc4drivers.github.io/api/v1/index.json")
MAX_C4Z = 50 * 1024 * 1024

PASS, WARN, FAIL = "✅", "⚠️", "❌"


class Report:
    def __init__(self, title: str):
        self.title = title
        self.lines: list[tuple[str, str]] = []
        self.drivers: list[dict] = []

    def add(self, mark: str, msg: str):
        self.lines.append((mark, msg))

    @property
    def ok(self) -> bool:
        return all(m != FAIL for m, _ in self.lines)

    def markdown(self) -> str:
        out = [f"### {self.title}", ""]
        out += [f"{m} {msg}" for m, msg in self.lines]
        if self.drivers:
            out += ["", "| File | Name | driver.xml version | Proxies |", "|---|---|---|---|"]
            for d in self.drivers:
                out.append(f"| `{d['file']}` | {d['name']} | {d['version']} | {', '.join(d['proxies']) or '–'} |")
        out += ["", "✅ passed, ⚠️ listed anyway but worth fixing, ❌ blocks listing"]
        return "\n".join(out) + "\n"


# ---------------------------------------------------------------- issue forms

def parse_form(body: str) -> dict[str, str]:
    """GitHub issue forms render as '### Label' followed by the answer."""
    fields, label, buf = {}, None, []
    for line in (body or "").splitlines():
        m = re.match(r"^###\s+(.+?)\s*$", line)
        if m:
            if label:
                fields[label] = "\n".join(buf).strip()
            label, buf = m.group(1), []
        else:
            buf.append(line)
    if label:
        fields[label] = "\n".join(buf).strip()
    return {k: ("" if v == "_No response_" else v) for k, v in fields.items()}


def parse_categories(value: str) -> list[str]:
    """Category names or ids, comma- or newline-separated, any case."""
    known = {k.lower(): v for k, v in CATEGORIES.items()} | {v: v for v in CATEGORIES.values()}
    out = []
    for c in re.split(r"[,\n]", value):
        slug = known.get(c.strip().lower())
        if slug and slug not in out:
            out.append(slug)
    return out


def clean_repo(value: str) -> str | None:
    v = value.strip().removeprefix("https://github.com/").removesuffix(".git").strip("/")
    return v if REPO_RE.match(v) else None


# ---------------------------------------------------------------- checks

def published_ids() -> dict[str, str]:
    try:
        with urllib.request.urlopen(PUBLISHED_INDEX, timeout=20) as r:
            ix = json.load(r)
        return {d["filename"]: d["repo"] for d in ix.get("drivers", [])}
    except (urllib.error.URLError, ValueError, TimeoutError):
        return {}


def lua_syntax(z: zipfile.ZipFile) -> list[str]:
    # Control4 runs Lua 5.1; newer compilers reject valid 5.1 code
    luac = shutil.which("luac5.1")
    if not luac:
        return []
    errors = []
    with tempfile.TemporaryDirectory() as tmp:
        for name in z.namelist():
            if not name.endswith(".lua") or sync._safe_name(name) is None:
                continue
            f = Path(tmp) / "x.lua"
            f.write_bytes(z.read(name))
            r = subprocess.run([luac, "-p", str(f)], capture_output=True, text=True)
            if r.returncode:
                errors.append(f"{name}: {r.stderr.strip().split(':', 2)[-1].strip()}")
    return errors


def check_repo(full: str, entry: dict, report: Report, tag: str | None = None,
               adding: bool = False) -> None:
    meta = sync.api(f"/repos/{full}")
    if meta is None:
        report.add(FAIL, f"`{full}` doesn't exist or isn't public.")
        return
    if meta.get("private"):
        report.add(FAIL, f"`{full}` is private.")
        return
    report.add(PASS, f"Repository [{full}]({meta['html_url']}) is public.")
    if meta.get("archived"):
        report.add(WARN, "The repository is archived.")
    if adding and (ROOT / "registry" / f"{full}.yml").exists():
        report.add(FAIL, f"`{full}` is already listed. New releases show up on their own.")

    lic = (meta.get("license") or {}).get("spdx_id")
    if lic and lic != "NOASSERTION":
        report.add(PASS, f"License: {lic}.")
    else:
        report.add(WARN, "No license file. The driver is listed with a link to your release, "
                         "but adding a license (MIT, Apache-2.0, GPL…) lets others reuse it.")

    rels = [r for r in (sync.api(f"/repos/{full}/releases?per_page=30") or []) if not r.get("draft")]
    if tag:
        rels = [r for r in rels if r["tag_name"] == tag]
        if not rels:
            report.add(FAIL, f"No published release tagged `{tag}`.")
            return
    rel = next((r for r in rels if any(sync.match_rule(entry, a["name"]) and a["name"].endswith(".c4z")
                                       for a in r["assets"])), None)
    if rel is None:
        report.add(FAIL, "No release has a `.c4z` file attached. Publish a GitHub release with the "
                         "driver file as an asset.")
        return
    assets = [a for a in rel["assets"] if a["name"].endswith(".c4z") and sync.match_rule(entry, a["name"])]
    report.add(PASS, f"Release [{rel['tag_name']}]({rel['html_url']}) has {len(assets)} `.c4z` "
                     f"file{'s' if len(assets) != 1 else ''}.")

    taken = published_ids()
    with tempfile.TemporaryDirectory() as tmp:
        for a in assets:
            if a["size"] > MAX_C4Z:
                report.add(FAIL, f"`{a['name']}` is larger than 50 MB.")
                continue
            path = Path(tmp) / a["name"]
            try:
                sync.download(a["browser_download_url"], path,
                              (a.get("digest") or "").removeprefix("sha256:") or None)
            except (ValueError, urllib.error.URLError) as ex:
                report.add(FAIL, f"`{a['name']}`: {ex}")
                continue
            check_file(path, a["name"], full, taken, report)


def check_file(path: Path, name: str, key: str, taken: dict, report: Report) -> None:
    owner_of = taken.get(name)
    if owner_of and owner_of != key:
        report.add(WARN, f"`{name}` has the same file name as a driver from {owner_of}. Both are "
                         f"listed, but Control4 tells drivers apart by file name, so installing one "
                         f"replaces the other. Renaming yours avoids that.")
    out = path.parent / (path.name + ".x")
    out.mkdir(exist_ok=True)
    try:
        info = sync.inspect_c4z(path, out)
    except (ValueError, zipfile.BadZipFile) as ex:
        report.add(FAIL, f"`{name}`: {ex}")
        return
    report.drivers.append({"file": name, "name": info.get("name") or "–",
                           "version": info.get("version") or "–", "proxies": info["proxies"]})
    if info["encrypted"]:
        report.add(WARN, f"`{name}` ships an encrypted driver.lua, so people can't read what it runs.")
    for issue in info["issues"]:
        if "encrypted" not in issue:
            report.add(WARN, f"`{name}`: {issue}")
    if not info["encrypted"]:
        for e in lua_syntax(zipfile.ZipFile(path))[:5]:
            report.add(FAIL, f"`{name}`: Lua syntax error in {e}")


def check_web(key: str, entry: dict, report: Report, adding: bool = False) -> None:
    if adding and (ROOT / "registry" / f"{key}.yml").exists():
        report.add(FAIL, f"`registry/{key}.yml` already exists. Pick another project name.")
    try:
        req = urllib.request.Request(entry["homepage"], headers={"User-Agent": sync.UA})
        urllib.request.urlopen(req, timeout=30).close()
        report.add(PASS, f"Project page [{entry['homepage']}]({entry['homepage']}) loads.")
    except (urllib.error.URLError, TimeoutError, ValueError) as ex:
        report.add(WARN, f"The project page didn't load for the check ({ex}). Make sure it opens in a browser.")
    if entry.get("license"):
        report.add(PASS, f"License: {entry['license']}.")
    else:
        report.add(WARN, "No license given. The driver is listed with a link to your file, "
                         "but naming a license (MIT, Apache-2.0, GPL…) lets others reuse it.")
    if not entry.get("source"):
        report.add(WARN, "No link to the source. Unencrypted .c4z files carry their Lua, "
                         "but a source link helps people contribute.")
    taken = published_ids()
    with tempfile.TemporaryDirectory() as tmp:
        for rule in entry.get("drivers") or []:
            try:
                name = sync.web_filename(rule)
                with urllib.request.urlopen(urllib.request.Request(
                        rule["url"], headers={"User-Agent": sync.UA}), timeout=120) as r:
                    body = r.read(MAX_C4Z + 1)
            except (ValueError, urllib.error.URLError, TimeoutError) as ex:
                report.add(FAIL, f"`{rule['url']}`: {ex}")
                continue
            if len(body) > MAX_C4Z:
                report.add(FAIL, f"`{name}` is larger than 50 MB.")
                continue
            report.add(PASS, f"[{name}]({rule['url']}) downloads.")
            path = Path(tmp) / name
            path.write_bytes(body)
            check_file(path, name, key, taken, report)


def validate_web_entry(rel: str, data: dict, report: Report) -> None:
    extra = set(data) - WEB_KEYS
    if extra:
        report.add(FAIL, f"Unknown keys: {', '.join(sorted(extra))}.")
    if not URL_RE.match(str(data.get("homepage", ""))):
        report.add(FAIL, "`homepage:` must be an https link to the project page.")
    for k in ("readme", "issues", "source", "author_url"):
        if data.get(k) and not URL_RE.match(str(data[k])):
            report.add(FAIL, f"`{k}:` must be an https link.")
    rules = data.get("drivers") or []
    if not rules:
        report.add(FAIL, "`drivers:` must list at least one `url:` to a .c4z file.")
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) - WEB_RULE_KEYS or not URL_RE.match(str(rule.get("url", ""))):
            report.add(FAIL, f"Bad driver rule: {rule}")
            continue
        try:
            sync.web_filename(rule)
        except ValueError as ex:
            report.add(FAIL, str(ex))


def validate_entry(path: Path, data: dict, report: Report) -> None:
    rel = path.relative_to(ROOT / "registry").with_suffix("").as_posix()
    if "account" in data:
        validate_account_entry(rel, data, report)
        validate_common(data, report)
        return
    if "catalog" in data:
        validate_catalog_entry(data, report)
        validate_common(data, report)
        return
    if "repo" not in data:
        validate_web_entry(rel, data, report)
        validate_common(data, report)
        return
    if data.get("repo") != rel:
        report.add(FAIL, f"`repo:` must be `{rel}` to match the file name.")
    extra = set(data) - ENTRY_KEYS
    if extra:
        report.add(FAIL, f"Unknown keys: {', '.join(sorted(extra))}.")
    for rule in data.get("drivers") or []:
        if set(rule) - RULE_KEYS or not GLOB_RE.match(str(rule.get("asset", ""))):
            report.add(FAIL, f"Bad driver rule: {rule}")
    validate_common(data, report)


def validate_account_entry(rel: str, data: dict, report: Report) -> None:
    owner = rel.split("/")[0]
    if rel != f"{owner}/_account" or data.get("account") != owner:
        report.add(FAIL, f"An account entry is `registry/<account>/_account.yml` with `account: <account>` "
                         f"(here: `account: {owner}`).")
    extra = set(data) - sync.ACCOUNT_KEYS
    if extra:
        report.add(FAIL, f"Unknown keys: {', '.join(sorted(extra))}.")
    if not isinstance(data.get("skip") or [], list):
        report.add(FAIL, "`skip:` is a list of repository names.")


def check_account(entry: dict, report: Report) -> None:
    """List what the sync would pick up from the account, without downloading every driver
    (the preview step runs the real sync)."""
    listed = {e["repo"].lower() for e in sync.load_registry() if e.get("repo")}
    try:
        found = sync.discover(dict(entry, _file="", _key=f"{entry['account']}/_account"), listed)
    except ValueError as ex:
        report.add(FAIL, str(ex))
        return
    own = sorted(r for r in listed if r.startswith(entry["account"].lower() + "/"))
    report.add(PASS, f"`{entry['account']}`: {len(own)} repos already have their own entry.")
    if found:
        report.add(PASS, f"{len(found)} more repos with `.c4z` releases will be listed automatically: "
                         + ", ".join(f"`{f['repo'].split('/', 1)[1]}`" for f in found) + ".")
    else:
        report.add(WARN, "No other repos with `.c4z` releases yet; new ones will show up on their own.")


def validate_catalog_entry(data: dict, report: Report) -> None:
    extra = set(data) - CATALOG_KEYS
    if extra:
        report.add(FAIL, f"Unknown keys: {', '.join(sorted(extra))}.")
    for k in ("catalog", "homepage"):
        if not URL_RE.match(str(data.get(k, ""))):
            report.add(FAIL, f"`{k}:` must be an https link.")
    if data.get("page") and not (URL_RE.match(str(data["page"])) and "{slug}" in data["page"]):
        report.add(FAIL, "`page:` must be an https link with `{slug}` where the catalog item's slug goes.")
    cats = [c for v in (data.get("category_map") or {}).values() for c in v]
    cats += [c for o in (data.get("overrides") or {}).values() for c in (o or {}).get("categories", [])]
    bad = sorted({c for c in cats if c not in CATEGORIES.values()})
    if bad:
        report.add(FAIL, f"Unknown categories in `category_map`/`overrides`: {', '.join(bad)}.")


def check_catalog(key: str, entry: dict, report: Report) -> None:
    try:
        req = urllib.request.Request(entry["catalog"], headers={"User-Agent": sync.UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            items = json.load(r)
        assert isinstance(items, list)
    except (urllib.error.URLError, TimeoutError, ValueError, AssertionError) as ex:
        report.add(FAIL, f"The catalog didn't load as a JSON list ({ex}).")
        return
    repos, drivers, problems = {}, {}, []
    sync.collect_catalog(dict(entry, _key=key, _file=f"registry/{key}.yml"), {}, repos, drivers, {}, problems, [])
    for p in problems:
        report.add(WARN, p)
    if not drivers:
        report.add(FAIL, "The catalog lists no .c4z files.")
        return
    report.add(PASS, f"The catalog lists {len(drivers)} drivers in {len(repos)} projects.")
    owner = key.split("/")[0]
    unmapped = sorted({i.get("category") for i in items if i.get("category") and f"{owner}/{i.get('slug')}" in repos}
                      - set(entry.get("category_map") or {}))
    if unmapped:
        report.add(WARN, f"Catalog categories without a mapping (they get `categories:`): {', '.join(unmapped)}.")
    d = next(iter(drivers.values()))
    v = d["versions"][0]
    with tempfile.TemporaryDirectory() as tmp:
        try:
            with urllib.request.urlopen(urllib.request.Request(v["url"], headers={"User-Agent": sync.UA}), timeout=120) as r:
                body = r.read(MAX_C4Z + 1)
        except (urllib.error.URLError, TimeoutError) as ex:
            report.add(WARN, f"`{d['filename']}` didn't download ({ex}). Drivers are listed from the catalog until it does.")
            return
        if hashlib.sha256(body).hexdigest() != v["sha256"]:
            report.add(WARN, f"`{d['filename']}` didn't download as the file the catalog describes (a bot check?). "
                             "Drivers are listed from the catalog until it does.")
            return
        report.add(PASS, f"[{d['filename']}]({v['url']}) downloads and matches the catalog's sha256.")
        path = Path(tmp) / d["filename"]
        path.write_bytes(body)
        check_file(path, d["filename"], d["repo"], published_ids(), report)


def validate_common(data: dict, report: Report) -> None:
    g = data.get("group")
    if g is not None and not (isinstance(g, bool) or (isinstance(g, str) and g.lower().endswith(".c4z") and "/" not in g)):
        report.add(FAIL, "`group:` is `true` or the file name of the main driver (`main.c4z`).")
    bad = [c for c in data.get("categories", []) if c not in CATEGORIES.values()]
    if bad:
        report.add(FAIL, f"Unknown categories: {', '.join(bad)}. Use: {', '.join(sorted(CATEGORIES.values()))}.")
    for spec in [data.get("logo")] + [r.get("logo") for r in data.get("drivers") or []]:
        if spec:
            try:
                sync.fetch_logo(spec)
            except (ValueError, urllib.error.URLError) as ex:
                report.add(FAIL, str(ex))


# ---------------------------------------------------------------- commands

def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]


def web_entry_yaml(e: dict) -> str:
    order = ["name", "author", "homepage", "description", "source", "readme", "license", "categories", "logo"]
    out = {k: e[k] for k in order if e.get(k)}
    out["drivers"] = [{"url": d["url"]} for d in e["drivers"]]
    return yaml.safe_dump(out, sort_keys=False, allow_unicode=True, width=200)


def entry_yaml(e: dict) -> str:
    lines = [f"repo: {e['repo']}", f"categories: [{', '.join(e['categories'])}]"]
    if e.get("logo"):
        lines.append(f"logo: {e['logo']}")
    if e.get("drivers"):
        lines.append("drivers:")
        lines += [f'  - asset: "{d["asset"]}"' for d in e["drivers"]]
    return "\n".join(lines) + "\n"


def add_web(form: dict, report: Report) -> Report:
    name = form.get("Project name", "").strip()
    author = form.get("Author", "").strip()
    links = [x.strip() for x in form.get("Driver download links", "").split() if x.strip()]
    fields = {"homepage": form.get("Project page", "").strip(),
              "source": form.get("Source code (optional)", "").strip(),
              "readme": form.get("README link (optional)", "").strip(),
              "logo": form.get("Logo (optional)", "").strip()}
    lic = form.get("License (optional)", "").strip()
    key = f"{slug(author)}/{slug(name)}"
    if not (name and author and SLUG_RE.match(slug(author)) and SLUG_RE.match(slug(name))):
        report.add(FAIL, "Fill in the project name and author.")
        return report
    bad = [k for k, v in fields.items() if v and not URL_RE.match(v)] + [x for x in links if not URL_RE.match(x)]
    if bad or not fields["homepage"] or not links:
        report.add(FAIL, "The project page and every download link must be https:// links.")
        return report
    if lic and not re.match(r"^[A-Za-z0-9.+-]{1,40}$", lic):
        report.add(FAIL, "Give the license as an SPDX name like `MIT` or `GPL-3.0-only`.")
        return report
    cats = parse_categories(form.get("Categories", ""))
    entry = {"key": key, "name": name[:100], "author": author[:100], "license": lic or None,
             "categories": cats or ["utility"], "drivers": [{"url": x} for x in links[:50]],
             **{k: v or None for k, v in fields.items()}}
    if entry["logo"]:
        try:
            sync.fetch_logo(entry["logo"])
            report.add(PASS, "Logo loads.")
        except (ValueError, urllib.error.URLError) as ex:
            report.add(FAIL, str(ex))
    check_web(key, entry, report, adding=True)
    report.entry = entry
    return report


def cmd_add(a) -> Report:
    form = parse_form(os.environ.get(a.issue_env, ""))
    report = Report("Driver check")
    if "Driver download links" in form:
        return add_web(form, report)
    full = clean_repo(form.get("GitHub repository", ""))
    if not full:
        report.add(FAIL, "The repository must look like `owner/repo`.")
        return report
    glob = (form.get(".c4z files") or "*.c4z").strip()
    globs = [g.strip() for g in glob.split(",") if g.strip()]
    if not all(GLOB_RE.match(g) for g in globs):
        report.add(FAIL, "File names must end in `.c4z` (wildcards like `*.c4z` are fine).")
        return report
    cats = parse_categories(form.get("Categories", ""))
    logo = form.get("Logo (optional)", "").strip()
    if logo and not re.match(r"^https://[^\s\"'<>]{1,400}$", logo):
        report.add(FAIL, "The logo must be an https:// link to a PNG, JPEG or WebP image.")
        return report
    entry = {"repo": full, "categories": cats or ["utility"], "logo": logo or None,
             "drivers": [{"asset": g} for g in globs] if globs != ["*.c4z"] else None}
    if logo:
        try:
            sync.fetch_logo(logo)
            report.add(PASS, "Logo loads.")
        except (ValueError, urllib.error.URLError) as ex:
            report.add(FAIL, str(ex))
    check_repo(full, entry, report, adding=True)
    report.entry = entry
    return report


def check_upload(folder: Path, report: Report) -> None:
    rel = folder.relative_to(ROOT / "registry").as_posix()
    entry = folder / "entry.yml"
    if not entry.exists():
        report.add(FAIL, f"`registry/{rel}/` needs an `entry.yml` beside the .c4z files.")
        return
    if (ROOT / "registry" / f"{rel}.yml").exists():
        report.add(FAIL, f"`registry/{rel}.yml` already exists. Use one or the other.")
    data = yaml.safe_load(entry.read_text()) or {}
    extra = set(data) - UPLOAD_KEYS
    if extra:
        report.add(FAIL, f"Unknown keys in entry.yml: {', '.join(sorted(extra))}.")
    if not data.get("name"):
        report.add(FAIL, "`name:` is missing from entry.yml.")
    for k in ("homepage", "readme", "issues", "source", "author_url"):
        if data.get(k) and not URL_RE.match(str(data[k])):
            report.add(FAIL, f"`{k}:` must be an https link.")
    for rule in data.get("drivers") or []:
        if not isinstance(rule, dict) or set(rule) - UPLOAD_RULE_KEYS or not (folder / str(rule.get("file"))).is_file():
            report.add(FAIL, f"Bad driver rule (each `file:` must name a .c4z in the folder): {rule}")
    validate_common(data, report)
    others = [p.name for p in folder.iterdir() if p.name not in UPLOAD_FILES and p.suffix != ".c4z"]
    if others:
        report.add(FAIL, f"Only entry.yml, README.md and .c4z files belong in the folder, not: {', '.join(sorted(others))}.")
    files = sorted(folder.glob("*.c4z"))
    if not files:
        report.add(FAIL, "No .c4z file is uploaded.")
    if data.get("license"):
        report.add(PASS, f"License: {data['license']}.")
    else:
        report.add(WARN, "No license given. Naming one (MIT, Apache-2.0, GPL…) in entry.yml lets others reuse the driver.")
    taken = published_ids()
    with tempfile.TemporaryDirectory() as tmp:
        for f in files:
            if f.stat().st_size > MAX_UPLOAD:
                report.add(FAIL, f"`{f.name}` is larger than 25 MB.")
                continue
            report.add(PASS, f"`{f.name}` uploaded.")
            path = Path(tmp) / f.name
            shutil.copyfile(f, path)
            check_file(path, f.name, rel, taken, report)


def cmd_check(a) -> Report:
    report = Report("Registry entry check")
    folders = []
    for f in a.files:
        parts = Path(f).parts
        if len(parts) >= 4 and parts[0] == "registry":
            folder = ROOT / "registry" / parts[1] / parts[2]
            if len(parts) > 4:
                report.add(FAIL, f"`{f}`: uploaded files go straight into `registry/{parts[1]}/{parts[2]}/`.")
            elif folder not in folders and folder.is_dir():
                folders.append(folder)
            elif not folder.is_dir() and folder not in folders:
                folders.append(folder)
                report.add(PASS, f"`registry/{parts[1]}/{parts[2]}/` removed.")
    for folder in folders:
        if folder.is_dir():
            check_upload(folder, report)
    for f in a.files:
        if len(Path(f).parts) != 3:
            continue  # upload folders were checked above
        p = (ROOT / f).resolve()
        if not p.is_relative_to(ROOT / "registry") or p.suffix != ".yml":
            continue
        if not p.exists():
            report.add(PASS, f"`{f}` removed.")
            continue
        data = yaml.safe_load(p.read_text()) or {}
        validate_entry(p, data, report)
        if report.ok and "account" in data:
            check_account(data, report)
        elif report.ok and "catalog" in data:
            check_catalog(p.relative_to(ROOT / "registry").with_suffix("").as_posix(), data, report)
        elif report.ok and "repo" in data:
            check_repo(data["repo"], data, report)
        elif report.ok:
            check_web(p.relative_to(ROOT / "registry").with_suffix("").as_posix(), data, report)
    return report


def cmd_write_entry(a) -> None:
    e = json.loads(os.environ[a.entry_env])
    if "key" in e:
        owner, name = e["key"].split("/")
        assert SLUG_RE.match(owner) and SLUG_RE.match(name)
        assert all(URL_RE.match(e[k]) for k in ("homepage", "source", "readme", "logo") if e.get(k))
        assert e["drivers"] and all(URL_RE.match(d["url"]) for d in e["drivers"])
        assert all(c in CATEGORIES.values() for c in e["categories"])
        out = ROOT / "registry" / owner / f"{name}.yml"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(web_entry_yaml(e))
        print(out.relative_to(ROOT))
        return
    assert REPO_RE.match(e["repo"]) and all(c in CATEGORIES.values() for c in e["categories"])
    assert not e.get("logo") or re.match(r"^https://[^\s\"'<>]{1,400}$", e["logo"])
    assert all(GLOB_RE.match(d["asset"]) for d in e.get("drivers") or [])
    out = ROOT / "registry" / f"{e['repo']}.yml"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(entry_yaml(e))
    print(out.relative_to(ROOT))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("add"); p.add_argument("--issue-env", required=True)
    p = sub.add_parser("check"); p.add_argument("files", nargs="*")
    p = sub.add_parser("write-entry"); p.add_argument("--entry-env", required=True)
    for p in sub.choices.values():
        p.add_argument("--report", default="report.md")
    a = ap.parse_args()
    if a.cmd == "write-entry":
        return cmd_write_entry(a)
    report = {"add": cmd_add, "check": cmd_check}[a.cmd](a)
    Path(a.report).write_text(report.markdown())
    print(report.markdown())
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a") as f:
            f.write(f"ok={'true' if report.ok else 'false'}\n")
            if getattr(report, "entry", None):
                f.write(f"entry={json.dumps(report.entry)}\n")
    sys.exit(0 if report.ok or a.cmd != "check" else 1)


if __name__ == "__main__":
    main()

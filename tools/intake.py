#!/usr/bin/env python3
"""Check a driver repository for the registry, from an issue form or an entry file.

  intake.py add      --issue-env BODY_VAR       (Add a driver issue)
  intake.py update   --repo owner/repo --tag T  (a new release of a listed repo)
  intake.py check    registry/owner/repo.yml... (pull requests)
  intake.py write-entry --entry-env ENTRY_VAR   (write the YAML the add check produced)

Writes a Markdown report to --report and sets `ok` (and `entry`) in $GITHUB_OUTPUT.
"""
from __future__ import annotations

import argparse
import fnmatch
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
ENTRY_KEYS = {"repo", "categories", "drivers", "requires", "channels", "logo"}
RULE_KEYS = {"asset", "works_with", "requires", "logo"}
PUBLISHED_INDEX = os.environ.get("REGISTRY_INDEX_URL", "https://openc4drivers.github.io/registry/api/v1/index.json")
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
                         "driver file as an asset (the openc4drivers/actions publish action does this).")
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
            owner_of = taken.get(a["name"])
            if owner_of and owner_of != full:
                report.add(FAIL, f"`{a['name']}` is already listed by {owner_of}. Director tells drivers "
                                 f"apart by file name, so rename yours.")
            path = Path(tmp) / a["name"]
            try:
                sync.download(a["browser_download_url"], path,
                              (a.get("digest") or "").removeprefix("sha256:") or None)
                out = Path(tmp) / (a["name"] + ".x")
                out.mkdir()
                info = sync.inspect_c4z(path, out)
            except (ValueError, zipfile.BadZipFile, urllib.error.URLError) as ex:
                report.add(FAIL, f"`{a['name']}`: {ex}")
                continue
            report.drivers.append({"file": a["name"], "name": info.get("name") or "–",
                                   "version": info.get("version") or "–", "proxies": info["proxies"]})
            if info["encrypted"]:
                report.add(WARN, f"`{a['name']}` ships an encrypted driver.lua, so people can't read what it runs.")
            for issue in info["issues"]:
                if "encrypted" not in issue:
                    report.add(WARN, f"`{a['name']}`: {issue}")
            if not info["encrypted"]:
                errs = lua_syntax(zipfile.ZipFile(path))
                for e in errs[:5]:
                    report.add(FAIL, f"`{a['name']}`: Lua syntax error in {e}")


def validate_entry(path: Path, data: dict, report: Report) -> None:
    rel = path.relative_to(ROOT / "registry").with_suffix("").as_posix()
    if data.get("repo") != rel:
        report.add(FAIL, f"`repo:` must be `{rel}` to match the file name.")
    extra = set(data) - ENTRY_KEYS
    if extra:
        report.add(FAIL, f"Unknown keys: {', '.join(sorted(extra))}.")
    bad = [c for c in data.get("categories", []) if c not in CATEGORIES.values()]
    if bad:
        report.add(FAIL, f"Unknown categories: {', '.join(bad)}. Use: {', '.join(sorted(CATEGORIES.values()))}.")
    for rule in data.get("drivers") or []:
        if set(rule) - RULE_KEYS or not GLOB_RE.match(str(rule.get("asset", ""))):
            report.add(FAIL, f"Bad driver rule: {rule}")
    for spec in [data.get("logo")] + [r.get("logo") for r in data.get("drivers") or []]:
        if spec:
            try:
                sync.fetch_logo(spec)
            except (ValueError, urllib.error.URLError) as ex:
                report.add(FAIL, str(ex))


# ---------------------------------------------------------------- commands

def entry_yaml(e: dict) -> str:
    lines = [f"repo: {e['repo']}", f"categories: [{', '.join(e['categories'])}]"]
    if e.get("logo"):
        lines.append(f"logo: {e['logo']}")
    if e.get("drivers"):
        lines.append("drivers:")
        lines += [f'  - asset: "{d["asset"]}"' for d in e["drivers"]]
    return "\n".join(lines) + "\n"


def cmd_add(a) -> Report:
    form = parse_form(os.environ.get(a.issue_env, ""))
    report = Report("Driver check")
    full = clean_repo(form.get("GitHub repository", ""))
    if not full:
        report.add(FAIL, "The repository must look like `owner/repo`.")
        return report
    glob = (form.get(".c4z files") or "*.c4z").strip()
    globs = [g.strip() for g in glob.split(",") if g.strip()]
    if not all(GLOB_RE.match(g) for g in globs):
        report.add(FAIL, "File names must end in `.c4z` (wildcards like `*.c4z` are fine).")
        return report
    cats = [CATEGORIES[c.strip()] for c in form.get("Categories", "").split(",") if c.strip() in CATEGORIES]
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


def cmd_update(a) -> Report:
    report = Report(f"Update check for {a.repo} {a.tag}")
    full = clean_repo(a.repo or "")
    if not full or not TAG_RE.match(a.tag or ""):
        report.add(FAIL, "Expected a title like `Update owner/repo to v12`.")
        return report
    path = ROOT / "registry" / f"{full}.yml"
    if not path.exists():
        report.add(FAIL, f"`{full}` isn't listed yet. Open an **Add a driver** issue first.")
        return report
    check_repo(full, yaml.safe_load(path.read_text()), report, tag=a.tag)
    return report


def cmd_check(a) -> Report:
    report = Report("Registry entry check")
    for f in a.files:
        p = (ROOT / f).resolve()
        if not p.is_relative_to(ROOT / "registry") or p.suffix != ".yml":
            continue
        if not p.exists():
            report.add(PASS, f"`{f}` removed.")
            continue
        data = yaml.safe_load(p.read_text()) or {}
        validate_entry(p, data, report)
        if report.ok:
            check_repo(data["repo"], data, report)
    return report


def cmd_write_entry(a) -> None:
    e = json.loads(os.environ[a.entry_env])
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
    p = sub.add_parser("update"); p.add_argument("--repo"); p.add_argument("--tag")
    p = sub.add_parser("check"); p.add_argument("files", nargs="*")
    p = sub.add_parser("write-entry"); p.add_argument("--entry-env", required=True)
    for p in sub.choices.values():
        p.add_argument("--report", default="report.md")
    a = ap.parse_args()
    if a.cmd == "write-entry":
        return cmd_write_entry(a)
    report = {"add": cmd_add, "update": cmd_update, "check": cmd_check}[a.cmd](a)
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

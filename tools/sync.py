#!/usr/bin/env python3
"""Read registry/*.yml, fetch each repo's GitHub releases, inspect every .c4z,
and write data/index.json plus per-driver docs/icons and sanitized READMEs."""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import io
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, urljoin, urlparse
from xml.etree import ElementTree as ET

import yaml

from rtf import rtf_to_html
from sanitize import clean_html, rewrite_urls

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "cache"
DATA = ROOT / "data"
API = "https://api.github.com"
PUBLISHED_INDEX = os.environ.get("REGISTRY_INDEX_URL",
                                 "https://openc4drivers.github.io/api/v1/index.json")
UA = "openc4drivers-registry"
REGISTRY_REPO = os.environ.get("GITHUB_REPOSITORY", "openc4drivers/openc4drivers.github.io")

MAX_MEMBERS = 4000
MAX_UNZIPPED = 200 * 1024 * 1024
DOC_ASSET_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


# ---------------------------------------------------------------- GitHub API

def _token() -> str | None:
    tok = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if tok:
        return tok
    try:
        return subprocess.run(["gh", "auth", "token"], capture_output=True,
                              text=True, check=True).stdout.strip() or None
    except (OSError, subprocess.CalledProcessError):
        return None


TOKEN = _token()


_memo: dict[tuple[str, str], str | None] = {}
_memo_lock = threading.Lock()


def api(path: str, accept: str = "application/vnd.github+json", raw: bool = False):
    """GET with an ETag cache so unchanged resources cost no rate limit; each URL is fetched
    once per run (account discovery and the repo's own sync read the same releases)."""
    url = path if path.startswith("http") else API + path
    with _memo_lock:
        hit = (accept, url) in _memo
        body = _memo.get((accept, url))
    if not hit:
        body = _api_get(url, accept)
        with _memo_lock:
            _memo[(accept, url)] = body
    if body is None:
        return None
    return body if raw else json.loads(body)


def _api_get(url: str, accept: str) -> str | None:
    key = hashlib.sha1(f"{accept} {url}".encode()).hexdigest()
    cfile = CACHE / "api" / f"{key}.json"
    cached = json.loads(cfile.read_text()) if cfile.exists() else None
    req = urllib.request.Request(url, headers={
        "Accept": accept, "User-Agent": "openc4drivers-registry",
        "X-GitHub-Api-Version": "2022-11-28"})
    if TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    if cached and cached.get("etag"):
        req.add_header("If-None-Match", cached["etag"])
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read().decode("utf-8")
            cfile.parent.mkdir(parents=True, exist_ok=True)
            cfile.write_text(json.dumps({"etag": r.headers.get("ETag"), "body": body}))
    except urllib.error.HTTPError as e:
        if e.code == 304 and cached:
            body = cached["body"]
        elif e.code == 404:
            return None
        else:
            raise
    return body


def download(url: str, dest: Path, digest: str | None) -> Path:
    if dest.exists() and (not digest or _sha256(dest) == digest):
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "openc4drivers-registry"})
    with urllib.request.urlopen(req, timeout=120) as r, open(dest.with_suffix(".part"), "wb") as f:
        shutil.copyfileobj(r, f)
    dest.with_suffix(".part").rename(dest)
    if digest and _sha256(dest) != digest:
        raise ValueError(f"{dest.name}: sha256 mismatch with GitHub's asset digest")
    return dest


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- .c4z inspection

def _safe_name(name: str) -> str | None:
    n = posixpath.normpath(name.replace("\\", "/"))
    if n.startswith(("/", "../")) or n == ".." or n == ".":
        return None
    return n


def _text(el, tag):
    found = el.find(tag)
    return found.text.strip() if found is not None and found.text else None


def _icon_path(ref: str, names: dict) -> str | None:
    """Resolve an icon reference from driver.xml to a file in the archive. References come as
    'controller://driver/x/icons/a.png', 'icons/a.png' or 'a.gif', relative to the root or www/."""
    ref = re.sub(r"^controller://driver/[^/]+/", "", (ref or "").strip())
    ref = _safe_name(ref) if ref else None
    if not ref:
        return None
    stem, ext = posixpath.splitext(ref)
    images = (".png", ".gif", ".jpg", ".jpeg")
    for c in [ref] + ([stem + ".png"] if ext.lower() != ".png" else []):
        for n in (c, "www/" + c):
            if n in names and posixpath.splitext(n)[1].lower() in images:
                return n
        hits = sorted((n for n in names if n.endswith("/" + c)), key=len)
        if hits and posixpath.splitext(hits[0])[1].lower() in images:
            return hits[0]
    return None


def pick_icon(root, names: dict) -> str | None:
    """The icon driver.xml names: the first <Icon> set (largest size), then <large>/<small>,
    then a standard device icon; never an arbitrary image from the icons folder."""
    for parent in root.iter():
        icons = [c for c in parent if c.tag.lower() == "icon"]
        found = [(int(c.get("height") or 0), _icon_path(c.text, names)) for c in icons]
        found = [f for f in found if f[1]]
        if found:
            return max(found)[1]
    for tag in ("large", "small"):
        for el in root.iter(tag):
            hit = _icon_path(el.text, names)
            if hit:
                return hit
    for p in root.iter("proxy"):
        for attr in ("large_image", "small_image"):
            hit = _icon_path(p.get(attr), names)
            if hit:
                return hit
    for n in ("www/icons/device_lg.png", "www/icons/device_sm.png"):
        if n in names:
            return n
    return None


def inspect_c4z(path: Path, out_dir: Path) -> dict:
    """Parse driver.xml; extract icon and bundled docs into out_dir."""
    issues: list[str] = []
    z = zipfile.ZipFile(path)
    infos = z.infolist()
    if len(infos) > MAX_MEMBERS or sum(i.file_size for i in infos) > MAX_UNZIPPED:
        raise ValueError("archive too large")
    names = {}
    for i in infos:
        n = _safe_name(i.filename)
        if n is None:
            raise ValueError(f"unsafe path in archive: {i.filename!r}")
        if not i.is_dir():
            names[n] = i
    if "driver.xml" not in names:
        raise ValueError("no driver.xml")

    raw = z.read(names["driver.xml"])
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        raise ValueError(f"driver.xml does not parse: {e}")

    script = root.find("config/script")
    script_attrs = dict(script.attrib) if script is not None else {}
    encrypted = script_attrs.get("encryption", "0") not in ("", "0")
    proxies = []
    for p in root.findall("proxies/proxy"):
        name = (p.text or "").strip()
        if name and name not in proxies:
            proxies.append(name)
    version = _text(root, "version")
    if version and not version.isdigit():
        issues.append(f"driver.xml <version> is not an integer: {version}")

    # capabilities worth surfacing
    caps = root.find("capabilities")
    cap_names = sorted({c.tag for c in caps}) if caps is not None else []

    lua = [n for n in names if n.endswith(".lua")]
    meta = {
        "name": _text(root, "name"),
        "manufacturer": _text(root, "manufacturer"),
        "model": _text(root, "model"),
        "creator": _text(root, "creator"),
        "version": int(version) if version and version.isdigit() else version,
        "created": _text(root, "created"),
        "modified": _text(root, "modified"),
        "control": _text(root, "control"),
        "driver_type": _text(root, "driver"),
        "proxies": proxies,
        "capabilities": cap_names,
        "encrypted": encrypted,
        "jit": script_attrs.get("jit") == "1",
        "lua_files": len(lua),
        "files": len(names),
        "unzipped_bytes": sum(i.file_size for i in names.values()),
        "issues": issues,
    }
    if encrypted:
        issues.append("driver is encrypted")

    best = pick_icon(root, names)
    if best:
        (out_dir / "icon.png").write_bytes(z.read(names[best]))
        meta["icon"] = "icon.png"
        meta["icon_source"] = "c4z"

    # documentation
    doc_el = root.find("config/documentation")
    doc = {"html": None, "text": None, "files": []}
    if doc_el is not None:
        f = doc_el.get("file")
        if f:
            f = _safe_name(f)
            if f and f in names:
                ext = posixpath.splitext(f)[1].lower()
                if ext in (".html", ".htm"):
                    if re.search(rb"<script", z.read(names[f]), re.I):
                        doc["app"] = _extract_doc_app(z, names, f, out_dir)
                    else:
                        doc["html"] = _extract_doc_html(z, names, f, out_dir)
                else:
                    dest = out_dir / "docs" / posixpath.basename(f)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(z.read(names[f]))
                    doc["files"].append({"name": posixpath.basename(f),
                                         "href": f"docs/{posixpath.basename(f)}",
                                         "kind": ext.lstrip(".").upper()})
                    raw = z.read(names[f])
                    if ext == ".rtf":
                        doc["html"] = clean_html(rtf_to_html(raw.decode("cp1252", "replace")))
                    elif ext in (".txt", ".md"):
                        doc["text"] = raw.decode("utf-8", "replace")
                    elif ext == ".pdf":
                        doc["pdf"] = f"docs/{posixpath.basename(f)}"
        elif doc_el.text and doc_el.text.strip():
            doc["text"] = doc_el.text.strip()
    meta["doc"] = doc
    return meta


DOC_APP_EXT = DOC_ASSET_EXT | {".html", ".htm", ".js", ".mjs", ".css", ".json", ".svg", ".ico",
                              ".woff", ".woff2", ".ttf", ".otf", ".txt", ".md"}
MAX_DOC_APP = 20 * 1024 * 1024
# First thing in a scripted doc: run only inside the site's sandboxed frame (an opaque origin),
# otherwise stop and go to the driver's page; inside the frame, report the doc's height.
DOC_APP_GUARD = ('<script>if(self.origin!=="null"){window.stop();location.replace("%s")}'
                 'else addEventListener("DOMContentLoaded",function(){var b=document.body;'
                 'new ResizeObserver(function(){parent.postMessage({docHeight:'
                 'Math.ceil(b.getBoundingClientRect().height)+32},"*")}).observe(b)})</script>')


def _extract_doc_app(z, names, f, out_dir: Path) -> str:
    """Docs that run JavaScript (often a small React app) are copied as they are, with the
    top folder they live in (they fetch siblings like ../documentation.md), and shown in a
    sandboxed frame. Returns the entry page's path under out_dir."""
    base = f.split("/", 1)[0] if "/" in f else ""
    total = 0
    for n, info in names.items():
        if base and not n.startswith(base + "/"):
            continue
        if posixpath.splitext(n)[1].lower() not in DOC_APP_EXT:
            continue
        total += info.file_size
        if total > MAX_DOC_APP:
            raise ValueError("bundled docs larger than 20 MB")
        rel = posixpath.relpath(n, base) if base else n
        dest = out_dir / "doc-app" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = z.read(info)
        if n == f:
            m = re.search(rb"<head[^>]*>", data, re.I)
            at = m.end() if m else 0
            back = "../" * (rel.count("/") + 1)  # drivers/<id>/doc-app/<rel> -> drivers/<id>/
            data = data[:at] + (DOC_APP_GUARD % back).encode() + data[at:]
        dest.write_bytes(data)
    return "doc-app/" + (posixpath.relpath(f, base) if base else f)


def _extract_doc_html(z, names, f, out_dir: Path) -> str:
    base = posixpath.dirname(f)
    html = z.read(names[f]).decode("utf-8", "replace")
    m = re.search(r"<body[^>]*>(.*)</body>", html, re.S | re.I)
    if m:
        html = m.group(1)
    for n, info in names.items():
        if not n.startswith(base + "/") and base:
            continue
        if posixpath.splitext(n)[1].lower() not in DOC_ASSET_EXT:
            continue
        rel = posixpath.relpath(n, base) if base else n
        dest = out_dir / "docs" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(z.read(info))

    def fix(url: str) -> str | None:
        if url.startswith(("http://", "https://", "#", "mailto:")):
            return url
        rel = _safe_name(url.split("#")[0].split("?")[0])
        return f"docs/{rel}" if rel else None

    return clean_html(rewrite_urls(html, fix, fix))


# ---------------------------------------------------------------- logos

LOGO_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
MAX_LOGO = 1024 * 1024


def fetch_logo(spec: str) -> tuple[bytes, str]:
    """A manifest logo: a file under logos/ in this repo, or an https URL to an image."""
    if spec.startswith("https://"):
        cfile = CACHE / "logos" / hashlib.sha1(spec.encode()).hexdigest()
        if not cfile.exists():
            req = urllib.request.Request(spec, headers={"User-Agent": "openc4drivers-registry"})
            with urllib.request.urlopen(req, timeout=30) as r:
                ctype = r.headers.get_content_type()
                if ctype not in LOGO_TYPES:
                    raise ValueError(f"logo {spec}: {ctype} is not PNG, JPEG or WebP")
                body = r.read(MAX_LOGO + 1)
            if len(body) > MAX_LOGO:
                raise ValueError(f"logo {spec}: larger than 1 MB")
            cfile.parent.mkdir(parents=True, exist_ok=True)
            cfile.write_bytes(body)
            cfile.with_suffix(".type").write_text(LOGO_TYPES[ctype])
        return cfile.read_bytes(), cfile.with_suffix(".type").read_text()
    path = (ROOT / spec).resolve()
    if not path.is_relative_to(ROOT / "logos") or not path.is_file():
        raise ValueError(f"logo {spec}: not a file under logos/")
    ext = path.suffix.lower().replace(".jpeg", ".jpg")
    if ext not in LOGO_TYPES.values() or path.stat().st_size > MAX_LOGO:
        raise ValueError(f"logo {spec}: must be PNG, JPEG or WebP under 1 MB")
    return path.read_bytes(), ext


def write_logo(spec: str, dest_dir: Path, stem: str) -> str:
    data, ext = fetch_logo(spec)
    dest_dir.mkdir(parents=True, exist_ok=True)
    for old in dest_dir.glob(f"{stem}.*"):
        old.unlink()
    (dest_dir / f"{stem}{ext}").write_bytes(data)
    return f"{stem}{ext}"


# ---------------------------------------------------------------- drivers hosted outside GitHub

MAX_WEB_FILE = 50 * 1024 * 1024


def fetch_web_file(url: str) -> dict:
    """Conditional GET of a driver file anywhere on the web. The file is stored by its sha256."""
    if not url.startswith("https://"):
        raise ValueError(f"{url}: only https links are fetched")
    meta_file = CACHE / "web" / f"{hashlib.sha1(url.encode()).hexdigest()}.json"
    meta = json.loads(meta_file.read_text()) if meta_file.exists() else {}
    if meta and not (CACHE / "web" / f"{meta['sha256']}.bin").exists():
        meta = {}
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    if meta.get("etag"):
        req.add_header("If-None-Match", meta["etag"])
    if meta.get("last_modified"):
        req.add_header("If-Modified-Since", meta["last_modified"])
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            body = r.read(MAX_WEB_FILE + 1)
            if len(body) > MAX_WEB_FILE:
                raise ValueError(f"{url}: larger than 50 MB")
            sha = hashlib.sha256(body).hexdigest()
            (CACHE / "web").mkdir(parents=True, exist_ok=True)
            (CACHE / "web" / f"{sha}.bin").write_bytes(body)
            lm = r.headers.get("Last-Modified")
            if sha != meta.get("sha256"):
                meta = {"sha256": sha, "size": len(body), "first_seen": _now()}
            meta.update(etag=r.headers.get("ETag"), last_modified=lm,
                        modified=_iso(lm) if lm else meta.get("modified"))
            meta_file.write_text(json.dumps(meta))
    except urllib.error.HTTPError as e:
        if e.code != 304 or not meta:
            raise
    meta["path"] = str(CACHE / "web" / f"{meta['sha256']}.bin")
    return meta


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _iso(http_date: str) -> str | None:
    try:
        return parsedate_to_datetime(http_date).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None


def web_filename(rule: dict) -> str:
    name = rule.get("file") or unquote(posixpath.basename(urlparse(rule["url"]).path))
    if not name.lower().endswith(".c4z") or "/" in name:
        raise ValueError(f"{rule['url']}: set `file:` to the .c4z file name")
    return name


def previous_index() -> dict:
    """The published index keeps the version history of files that live at one fixed link."""
    try:
        req = urllib.request.Request(PUBLISHED_INDEX, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except (urllib.error.URLError, ValueError, TimeoutError):
        return {}


def readme_from_url(url: str) -> str | None:
    """A README linked from a non-GitHub entry: Markdown or HTML, relative links resolved."""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        ctype = r.headers.get_content_type()
        text = r.read(2 * 1024 * 1024).decode(r.headers.get_content_charset() or "utf-8", "replace")
    if ctype == "text/html" and not url.lower().endswith((".md", ".markdown")):
        m = re.search(r"<body[^>]*>(.*)</body>", text, re.S | re.I)
        html = m.group(1) if m else text
    else:
        from markdown_it import MarkdownIt
        html = MarkdownIt("commonmark", {"linkify": False}).enable(["table", "strikethrough"]).render(text)

    def resolve(u: str) -> str | None:
        if u.startswith("#"):
            return u
        full = urljoin(url, u)
        return full if full.startswith(("https://", "http://", "mailto:")) else None

    return clean_html(rewrite_urls(html, resolve, resolve))


# ---------------------------------------------------------------- drivers uploaded to the registry

def _git(*args: str, binary: bool = False):
    r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, check=False)
    if r.returncode:
        return None
    return r.stdout if binary else r.stdout.decode()


def upload_history(path: Path) -> list[dict]:
    """Each commit that changed an uploaded file is a version, newest first, with a download
    link pinned to that commit. A file not committed yet (a local test) gets no link."""
    rel = path.relative_to(ROOT).as_posix()
    out = []
    for line in (_git("log", "--format=%H %cI", "--", rel) or "").splitlines():
        sha, when = line.split(" ", 1)
        blob = (_git("rev-parse", f"{sha}:{rel}") or "").strip()
        if not blob:
            continue  # the commit deleted the file
        cfile = CACHE / "uploads" / f"{blob}.c4z"
        if not cfile.exists():
            data = _git("cat-file", "blob", blob, binary=True)
            cfile.parent.mkdir(parents=True, exist_ok=True)
            cfile.write_bytes(data)
        out.append({"commit": sha, "published": when, "path": cfile,
                    "url": f"https://raw.githubusercontent.com/{REGISTRY_REPO}/{sha}/{rel}"})
    committed = out[0]["path"].read_bytes() if out else None
    if committed != path.read_bytes():
        out.insert(0, {"commit": None, "published": _now(), "path": path, "url": None})
    return out


def _driver_version(path: Path):
    try:
        with zipfile.ZipFile(path) as z:
            return _text(ET.fromstring(z.read("driver.xml")), "version")
    except (KeyError, zipfile.BadZipFile, ET.ParseError):
        return None


def collect_upload(e: dict, repos, drivers, owners, problems, jobs) -> None:
    key, folder = e["_key"], e["_upload_dir"]
    owner = key.split("/")[0]
    if owner not in owners:
        owners[owner] = {"login": owner, "name": e.get("author"), "avatar": None, "bio": None,
                         "url": e.get("author_url"), "blog": None, "type": "web"}
    tree = f"https://github.com/{REGISTRY_REPO}/tree/main/registry/{key}"
    home = e.get("homepage") or tree
    repo_rec = {
        "repo": key, "owner": owner, "name": e.get("name") or key.split("/")[1],
        "description": e.get("description"), "url": home, "homepage": e.get("homepage"), "stars": 0,
        "topics": [], "pushed_at": None, "license": e.get("license"), "license_name": e.get("license"),
        "archived": False, "categories": e.get("categories", []), "entry": e["_file"], "drivers": [],
        "releases": None, "readme": None, "latest_tag": None, "source": "upload", "group": e.get("group"),
        "host": (urlparse(home).netloc + urlparse(home).path).rstrip("/") if e.get("homepage") else f"registry/{key}",
        "issues_url": e.get("issues"), "readme_url": f"{tree}/README.md", "source_url": e.get("source") or tree,
    }
    repos[key] = repo_rec
    if e.get("logo"):
        try:
            repo_rec["logo"] = "repo-logos/" + write_logo(e["logo"], DATA / "repo-logos", key.replace("/", "__"))
        except (ValueError, urllib.error.URLError) as ex:
            problems.append(f"{key}: {ex}")
    rules = {r["file"]: r for r in e.get("drivers") or [] if r.get("file")}
    for f in sorted(folder.glob("*.c4z")):
        rule = rules.get(f.name, {})
        versions = []
        hist = upload_history(f)
        for h in hist:
            v = _driver_version(h["path"])
            data = h["path"].read_bytes()
            versions.append({
                "tag": None, "title": None, "channel": "stable", "published": h["published"],
                "notes_html": "", "url": h["url"], "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(), "downloads": None,
                "release_url": f"https://github.com/{REGISTRY_REPO}/commit/{h['commit']}" if h["commit"] else tree,
                "extras": [], "_v": v,
            })
        for k, v in enumerate(versions):
            if k:  # the newest version is named after inspection
                tag = f"v{v['_v']}" if v["_v"] is not None else v["sha256"][:7]
                if any(x["tag"] == tag for x in versions[:k]):
                    tag += f" ({v['sha256'][:7]})"
                v["tag"] = v["title"] = tag
        for v in versions:
            v.pop("_v")
        d = {
            "id": None, "filename": f.name, "repo": key, "owner": owner,
            "categories": e.get("categories", []), "works_with": rule.get("works_with", []),
            "requires": rule.get("requires", e.get("requires", [])),
            "versions": versions, "_path": str(hist[0]["path"]),
            "_logo": rule.get("logo"), "_logo_fallback": e.get("logo"),
        }
        drivers[(key, f.name)] = d
        jobs.append(d)
    if not list(folder.glob("*.c4z")):
        problems.append(f"{key}: no .c4z files uploaded")
    readme = folder / "README.md"
    if readme.exists():
        from markdown_it import MarkdownIt
        html = MarkdownIt("commonmark").enable(["table", "strikethrough"]).render(readme.read_text(errors="replace"))
        raw = f"https://raw.githubusercontent.com/{REGISTRY_REPO}/main/registry/{key}/"
        blob = f"https://github.com/{REGISTRY_REPO}/blob/main/registry/{key}/"

        def resolver(base):
            def resolve(u: str) -> str | None:
                if u.startswith("#"):
                    return u
                full = urljoin(base, u)
                return full if full.startswith(("https://", "http://", "mailto:")) else None
            return resolve

        repo_rec["readme"] = clean_html(rewrite_urls(html, resolver(blob), resolver(raw)))


# ---------------------------------------------------------------- sync

def load_registry() -> list[dict]:
    entries = []
    reg = ROOT / "registry"
    for p in sorted(reg.glob("*/*.yml")):
        e = yaml.safe_load(p.read_text()) or {}
        e["_file"] = str(p.relative_to(ROOT))
        e["_key"] = p.relative_to(reg).with_suffix("").as_posix()
        entries.append(e)
    # uploaded drivers: registry/<author>/<name>/entry.yml next to the .c4z files
    for p in sorted(reg.glob("*/*/entry.yml")):
        e = yaml.safe_load(p.read_text()) or {}
        e["_file"] = str(p.relative_to(ROOT))
        e["_key"] = p.parent.relative_to(reg).as_posix()
        e["_upload_dir"] = p.parent
        entries.append(e)
    return entries


RELEASES_ACCEPT = "application/vnd.github.html+json"
ACCOUNT_KEYS = {"account", "categories", "skip", "forks", "logo", "group", "requires"}


def releases_of(full: str) -> list[dict]:
    return [r for r in (api(f"/repos/{full}/releases?per_page=100", accept=RELEASES_ACCEPT) or [])
            if not r.get("draft")]


def discover(acct: dict, listed: set[str]) -> list[dict]:
    """registry/<owner>/_account.yml: every public repo of the account whose GitHub releases
    carry a .c4z becomes an entry, so new driver repos show up without a new file. A repo with
    its own registry/<owner>/<repo>.yml keeps that entry (categories, rules); `skip:` leaves
    repos out, and forks are left out unless `forks: true`."""
    owner = acct["account"]
    skip = {s.lower() for s in acct.get("skip") or []}
    if api(f"/users/{owner}") is None:
        GONE.add(acct["_file"])
        raise ValueError(f"account {owner} not found")
    repos, page = [], 1
    while True:
        batch = api(f"/users/{owner}/repos?type=owner&sort=full_name&per_page=100&page={page}") or []
        repos += batch
        if len(batch) < 100:
            break
        page += 1
    out = []
    for m in repos:
        full = m["full_name"]
        if (full.lower() in listed or m["name"].lower() in skip or m.get("private")
                or (m.get("fork") and not acct.get("forks"))):
            continue
        rels = releases_of(full)
        if not any(a["name"].lower().endswith(".c4z") for r in rels for a in r["assets"]):
            continue  # not a driver repo (or no driver released yet)
        out.append({"repo": full, "categories": acct.get("categories") or guess_categories(m), "logo": acct.get("logo"),
                    "group": acct.get("group"), "requires": acct.get("requires", []),
                    "_file": acct["_file"], "_key": full, "_account": acct["_key"]})
    return out


DISCOVER_FILE = "discover.yml"
# a guess for repos found by account or topic that have no entry of their own: the first
# category whose words appear in the repo's name, description or topics
CATEGORY_WORDS = [
    ("home-assistant", r"home[- ]?assistant|\bhass\b"),
    ("cameras", r"camera|doorbell|nvr|\bcam\b|protect"),
    ("security", r"alarm|security|\block|garage|panel"),
    ("climate", r"thermostat|hvac|climate|\bfan\b|heat|daikin|ecobee|venstar|nuheat"),
    ("shades", r"shade|blind|curtain"),
    ("lighting", r"light|dimmer|\bled\b|wled|lamp|hue\b"),
    ("av", r"\btv\b|televis|audio|video|\bavr\b|receiver|amp\b|speaker|projector|xbox|apple ?tv|roku|denon|sonos|music|radio|siriusxm|media"),
    ("sensors", r"sensor|motion|temperature|humidity|air ?quality|airgradient"),
    ("power", r"\bups\b|\bpdu\b|power|energy|solar|battery|generator|charger|enphase"),
    ("ui", r"navigator|touchscreen|\bui\b|wallpaper"),
    ("io", r"\brelay|contact|\bgpio|serial"),
    ("integration", r"mqtt|webhook|\bapi\b|bridge|http|rest\b"),
    ("utility", r"syslog|\blog\b|logger|monitor|timer|scheduler|utility|tool"),
]


def guess_categories(meta: dict) -> list[str]:
    text = " ".join([meta.get("name") or "", meta.get("description") or "", " ".join(meta.get("topics") or [])])
    text = re.sub(r"[-_]", " ", text.lower())
    return [next((c for c, rx in CATEGORY_WORDS if re.search(rx, text)), "utility")]


def discover_topics(cfg: dict, listed: set[str], skip_owners: set[str]) -> list[dict]:
    """discover.yml: every public repo with one of these GitHub topics and a .c4z attached to a
    release is listed, so authors only have to tag their repo. Repos with an entry (or under a
    followed account) keep it; `skip:` leaves repos or whole owners out."""
    skip = {s.lower() for s in cfg.get("skip") or []}
    tools = ROOT / "tools.yml"
    tool_repos = {t["repo"].lower() for g in (yaml.safe_load(tools.read_text()) if tools.exists() else []) or []
                  for t in g.get("tools") or []}
    found, seen = [], set()
    for topic in cfg.get("topics") or []:
        page = 1
        while page <= 10:  # the search API stops at 1000 results
            res = api(f"/search/repositories?q=topic:{topic}+fork:false+archived:false&sort=updated&per_page=100&page={page}")
            items = (res or {}).get("items") or []
            for m in items:
                full, owner = m["full_name"], m["owner"]["login"].lower()
                if (full.lower() in seen or full.lower() in listed or full.lower() in tool_repos
                        or full.lower() in skip or owner in skip or owner in skip_owners or m.get("private")):
                    continue
                seen.add(full.lower())
                rels = releases_of(full)
                if not any(a["name"].lower().endswith(".c4z") for r in rels for a in r["assets"]):
                    continue  # tagged, but no driver released: not listed
                found.append({"repo": full, "categories": guess_categories(m), "_file": DISCOVER_FILE,
                              "_key": full, "_account": "discover"})
            if len(items) < 100:
                break
            page += 1
    return found


def match_rule(entry: dict, asset: str) -> dict | None:
    rules = entry.get("drivers") or [{"asset": "*.c4z"}]
    for r in rules:
        if fnmatch.fnmatchcase(asset, r["asset"]):
            return r
    return None


def channel_for(entry: dict, rel: dict) -> str:
    for ch, pattern in (entry.get("channels") or {}).items():
        if re.search(pattern, rel["tag_name"]):
            return ch
    return "pre-release" if rel.get("prerelease") else "stable"


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def readme_for(repo: str, ref: str) -> str | None:
    html = api(f"/repos/{repo}/readme?ref={ref}", accept="application/vnd.github.html", raw=True)
    if not html:
        return None
    m = re.search(r'data-path="([^"]*)"', html)
    base = posixpath.dirname(m.group(1)) if m else ""

    def resolve(url: str, kind: str) -> str | None:
        if url.startswith(("http://", "https://", "mailto:", "//")):
            return url
        if url.startswith("#"):
            return "#" + url[1:].removeprefix("user-content-")
        path = _safe_name(posixpath.join(base, url.split("#")[0]))
        if not path:
            return None
        frag = "#" + url.split("#", 1)[1] if "#" in url else ""
        if kind == "src":
            return f"https://raw.githubusercontent.com/{repo}/{ref}/{path}"
        return f"https://github.com/{repo}/blob/{ref}/{path}{frag}"

    html = rewrite_urls(html, lambda u: resolve(u, "href"), lambda u: resolve(u, "src"))
    html = re.sub(r'id="user-content-', 'id="', html)
    return clean_html(html)


def collect_web(e: dict, prev: dict, repos, drivers, owners, problems, jobs) -> None:
    """An entry for drivers hosted outside GitHub: each rule names a fixed https link to a .c4z.
    A new file at the link becomes a new version; older versions stay listed without a download."""
    key = e["_key"]
    owner = key.split("/")[0]
    if owner not in owners:
        owners[owner] = {"login": owner, "name": e.get("author"), "avatar": None, "bio": None,
                         "url": e.get("author_url"), "blog": None, "type": "web"}
    home = e["homepage"]
    repo_rec = {
        "repo": key, "owner": owner, "name": e.get("name") or key.split("/")[1],
        "description": e.get("description"), "url": home, "homepage": home, "stars": 0,
        "topics": [], "pushed_at": None, "license": e.get("license"), "license_name": e.get("license"),
        "archived": False, "categories": e.get("categories", []), "entry": e["_file"], "drivers": [],
        "releases": None, "readme": None, "latest_tag": None, "source": "web", "group": e.get("group"),
        "host": (urlparse(home).netloc + urlparse(home).path).rstrip("/"),
        "issues_url": e.get("issues"), "readme_url": e.get("readme"), "source_url": e.get("source"),
    }
    repos[key] = repo_rec
    if e.get("logo"):
        try:
            repo_rec["logo"] = "repo-logos/" + write_logo(e["logo"], DATA / "repo-logos", key.replace("/", "__"))
        except (ValueError, urllib.error.URLError) as ex:
            problems.append(f"{key}: {ex}")
    old = {d["filename"]: d["versions"] for d in prev.get("drivers", []) if d.get("repo") == key}
    rules, missing = e.get("drivers") or [], 0
    for rule in rules:
        try:
            name = web_filename(rule)
            f = fetch_web_file(rule["url"])
        except (ValueError, urllib.error.URLError, TimeoutError) as ex:
            failed(problems, e["_file"], key, str(ex))
            missing += isinstance(ex, urllib.error.HTTPError) and ex.code in (404, 410)
            continue
        history = [dict(v) for v in old.get(name, [])]
        if history and history[0].get("sha256") == f["sha256"]:
            current, history = history[0], history[1:]
            current["url"] = rule["url"]
        else:
            current = {"tag": None, "title": None, "channel": "stable",
                       "published": f.get("modified") or f["first_seen"], "notes_html": "",
                       "url": rule["url"], "size": f["size"], "sha256": f["sha256"], "downloads": None,
                       "release_url": home, "extras": []}
        for v in history:
            v["url"] = None  # the link now serves the newer file
        d = {
            "id": None, "filename": name, "repo": key, "owner": owner,
            "categories": e.get("categories", []), "works_with": rule.get("works_with", []),
            "requires": rule.get("requires", e.get("requires", [])),
            "versions": [current] + history, "_path": f["path"],
            "_logo": rule.get("logo"), "_logo_fallback": e.get("logo"),
        }
        drivers[(key, name)] = d
        jobs.append(d)
    if rules and missing == len(rules):
        GONE.add(e["_file"])
    if e.get("readme"):
        try:
            repo_rec["readme"] = readme_from_url(e["readme"])
        except (urllib.error.URLError, TimeoutError, ValueError) as ex:
            failed(problems, e["_file"], key, f"README fetch failed ({ex})")


# ---------------------------------------------------------------- driver catalogs

class Blocked(Exception):
    """A download link answered with a web page (a bot check) instead of the file."""


blocked_hosts: set[str] = set()
catalog_lock = threading.Lock()  # one catalog download at a time, so a bot check is seen once


def fetch_catalog_file(url: str, sha256: str) -> Path:
    """A catalog file is fixed by its sha256, so each one is downloaded once and kept."""
    dest = CACHE / "catalog" / f"{sha256}.c4z"
    if dest.exists():
        return dest
    if not url:
        raise ValueError("the catalog no longer offers this version")
    host = urlparse(url).netloc
    with catalog_lock:
        if host in blocked_hosts:
            raise Blocked(url)
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=120) as r:
            body = r.read(MAX_WEB_FILE + 1)
        if hashlib.sha256(body).hexdigest() != sha256:
            if not body.startswith(b"PK"):
                blocked_hosts.add(host)  # one bot-check page is enough; don't ask for the rest
                raise Blocked(url)
            raise ValueError(f"{url}: sha256 differs from the catalog's")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(body)
    return dest


def _markdown(text: str, base: str) -> str:
    from markdown_it import MarkdownIt
    html = MarkdownIt("commonmark").enable(["table", "strikethrough"]).render(text or "")

    def resolve(u: str) -> str | None:
        if u.startswith("#"):
            return u
        full = urljoin(base, u)
        return full if full.startswith(("https://", "http://", "mailto:")) else None

    return clean_html(rewrite_urls(html, resolve, resolve))


def collect_catalog(e: dict, prev: dict, repos, drivers, owners, problems, jobs) -> None:
    """A whole site's driver catalog (JSON) from one entry: each catalog item becomes a project,
    each of its versions a version, and its .c4z files drivers. New items show up on the next sync."""
    key = e["_key"]
    owner = key.split("/")[0]
    try:
        req = urllib.request.Request(e["catalog"], headers={"User-Agent": UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            items = json.load(r)
        if not isinstance(items, list):
            raise ValueError("the catalog isn't a list")
    except (urllib.error.URLError, TimeoutError, ValueError) as ex:
        raise RuntimeError(f"catalog fetch failed ({ex})") from ex
    owners.setdefault(owner, {"login": owner, "name": e.get("author"), "avatar": None, "bio": None,
                              "url": e.get("author_url") or e.get("homepage"), "blog": None, "type": "web"})
    logo = None
    if e.get("logo"):
        try:
            logo = "repo-logos/" + write_logo(e["logo"], DATA / "repo-logos", owner)
            owners[owner]["logo"] = logo
        except (ValueError, urllib.error.URLError) as ex:
            problems.append(f"{key}: {ex}")
    base = e["catalog"]
    cmap = e.get("category_map") or {}
    overrides = e.get("overrides") or {}
    skip = set(e.get("skip") or [])
    old = {(d["repo"], d["filename"]): d["versions"] for d in prev.get("drivers", [])
           if d.get("repo", "").startswith(owner + "/")}
    for item in items:
        try:
            slug = str(item["slug"])
            if not re.match(r"^[a-z0-9][a-z0-9._-]{0,80}$", slug) or slug in skip:
                continue
            versions = sorted(item.get("versions") or [], key=lambda v: v.get("published") or "", reverse=True)
            files = {f["originalName"] for v in versions for f in v.get("files") or []
                     if str(f.get("originalName", "")).lower().endswith(".c4z") and "/" not in f["originalName"]}
            if not files:
                continue  # installers and archives only
            ikey = f"{owner}/{slug}"
            page = e["page"].replace("{slug}", slug) if e.get("page") else e.get("homepage")
            over = overrides.get(slug) or {}
            cats = over.get("categories") or cmap.get(item.get("category")) or e.get("categories", [])
            latest_notes = versions[0].get("notes") or "" if versions else ""
            readme = _markdown(latest_notes, page) if latest_notes.strip() else ""
            shots = [urljoin(base, s["url"]) for s in item.get("screenshots") or [] if s.get("url")]
            if shots:
                readme += "".join(f'<p><img src="{u}" alt="Screenshot"></p>' for u in shots)
                readme = clean_html(readme)
            repos[ikey] = {
                "repo": ikey, "owner": owner, "name": item.get("name") or slug,
                "description": item.get("summary") or None, "url": page, "homepage": page, "stars": 0,
                "topics": [], "pushed_at": versions[0].get("published") if versions else None,
                "license": e.get("license"), "license_name": e.get("license"),
                "archived": bool(item.get("archived")), "categories": cats, "entry": e["_file"],
                "drivers": [], "releases": None, "readme": readme or None, "group": e.get("group", True),
                "latest_tag": f"v{versions[0]['version']}" if versions else None, "source": "catalog",
                "host": (urlparse(page).netloc + urlparse(page).path).rstrip("/"),
                "issues_url": e.get("issues"), "readme_url": page, "source_url": e.get("source"),
            }
            if logo:
                repos[ikey]["logo"] = logo
            for name in sorted(files):
                vs = []
                for v in versions:
                    f = next((x for x in v.get("files") or [] if x.get("originalName") == name), None)
                    if not f or not re.fullmatch(r"[0-9a-f]{64}", str(f.get("sha256", ""))):
                        continue
                    tag = f"v{v['version']}"
                    vs.append({
                        "tag": tag, "title": tag, "channel": "stable", "published": v.get("published"),
                        "notes_html": _markdown(v["notes"], page) if v.get("notes") and v["notes"] != latest_notes else "",
                        "url": urljoin(base, f["url"]), "size": f.get("size"), "sha256": f["sha256"],
                        "downloads": None, "release_url": page,
                        "extras": [{"name": x["originalName"], "url": urljoin(base, x["url"]), "size": x.get("size")}
                                   for x in v.get("files") or []
                                   if str(x.get("originalName", "")).lower().endswith((".zip", ".pdf"))],
                        "_role": f.get("role"), "_driver_version": f.get("driverVersion"),
                    })
                # versions the catalog no longer lists stay in the history, without a download
                have = {v["sha256"] for v in vs}
                for v in old.get((ikey, name), []):
                    if v.get("sha256") and v["sha256"] not in have:
                        vs.append(dict(v, url=None, extras=[]))
                        have.add(v["sha256"])
                vs.sort(key=lambda v: v.get("published") or "", reverse=True)
                if not vs:
                    continue
                d = {
                    "id": None, "filename": name, "repo": ikey, "owner": owner, "categories": cats,
                    "works_with": [], "requires": [], "versions": vs, "_catalog": True,
                    "_logo": None, "_logo_fallback": None,
                }
                drivers[(ikey, name)] = d
                jobs.append(d)
        except (KeyError, TypeError, AttributeError) as ex:
            problems.append(f"{key}: skipped a catalog item it couldn't read ({ex!r})")


# ---------------------------------------------------------------- failures

FAILURES: dict[str, list[str]] = {}  # entry file -> what failed this run


def failed(problems: list, entry_file: str, label: str, msg: str) -> None:
    problems.append(f"{label}: {msg}")
    FAILURES.setdefault(entry_file, []).append(msg)


GONE: set[str] = set()  # entries whose repository or every download link no longer exists


def restore_previous(e: dict, prev: dict, repos, drivers, owners, jobs) -> int:
    """An entry that failed keeps what the last published index listed for it. A repo found
    through an account shares the account's entry file, so it is matched by its own key."""
    def mine(k: str, r: dict) -> bool:
        return k == e["repo"] if e.get("_account") else r.get("entry") == e["_file"]

    gone = {k for k, r in repos.items() if mine(k, r)}
    for k in gone:
        del repos[k]
    for k in [k for k, d in drivers.items() if d["repo"] in gone]:
        del drivers[k]
    jobs[:] = [d for d in jobs if d["repo"] not in gone]
    kept = 0
    for k, r in (prev.get("repos") or {}).items():
        if not mine(k, r):
            continue
        r = dict(r, drivers=[])
        rp = DATA / r["readme"] if r.get("readme") else None
        r["readme"] = rp.read_text() if rp and rp.is_file() else None
        if r.get("logo") and not (DATA / r["logo"]).is_file():
            r.pop("logo")
        repos[k] = r
        if r["owner"] not in owners and r["owner"] in (prev.get("owners") or {}):
            owners[r["owner"]] = prev["owners"][r["owner"]]
    for d in prev.get("drivers", []):
        if d.get("repo") in repos and mine(d["repo"], repos[d["repo"]]):
            d = {**d, "id": None, "_restored": True, "_logo": None, "_logo_fallback": None,
                 "_catalog": repos[d["repo"]].get("source") == "catalog"}
            for x in ("same_filename", "retired"):
                d.pop(x, None)
            drivers[(d["repo"], d["filename"])] = d
            jobs.append(d)
            kept += 1
    return kept


def collect_tools(prev: dict, problems: list) -> list[dict]:
    """tools.yml: open-source software for Control4 that isn't a driver, each a GitHub repo."""
    path = ROOT / "tools.yml"
    kept = {t["repo"]: t for t in prev.get("tools", [])}
    try:
        groups = yaml.safe_load(path.read_text()) if path.exists() else []
        assert isinstance(groups, list) and all(isinstance(g, dict) and g.get("group") for g in groups)
    except (yaml.YAMLError, AssertionError) as ex:
        failed(problems, "tools.yml", "tools.yml", f"couldn't be read ({type(ex).__name__}); kept the published tools")
        return list(kept.values())
    out = []
    for g in groups or []:
        for t in g.get("tools") or []:
            full = t["repo"]
            print(f"· {full} (tool)", file=sys.stderr)
            try:
                meta = api(f"/repos/{full}")
                if meta is None:
                    raise ValueError("repository not found")
                ref = meta["default_branch"]
                rel = api(f"/repos/{full}/releases/latest")
                lic = meta.get("license") or {}
                rec = {
                    "repo": full, "group": g["group"], "owner": meta["owner"]["login"], "name": meta["name"],
                    "avatar": meta["owner"]["avatar_url"], "description": t.get("about") or meta.get("description"),
                    "url": meta["html_url"], "homepage": meta.get("homepage") or None,
                    "stars": meta.get("stargazers_count", 0), "pushed_at": meta.get("pushed_at"),
                    "license": lic.get("spdx_id") if lic.get("spdx_id") not in (None, "NOASSERTION") else None,
                    "archived": meta.get("archived", False), "language": meta.get("language"),
                    "latest_tag": rel["tag_name"] if rel else None, "release_url": rel["html_url"] if rel else None,
                    "readme": None, "readme_url": f"{meta['html_url']}#readme",
                }
                html = readme_for(full, ref)
                if html is not None:
                    slug = "tool__" + full.replace("/", "__")
                    (DATA / "readme" / f"{slug}.html").write_text(html)
                    rec["readme"] = f"readme/{slug}.html"
            except Exception as ex:  # keep what the last good sync had
                failed(problems, "tools.yml", full, f"tool sync failed ({type(ex).__name__}: {ex})")
                rec = kept.get(full)
                if rec is None:
                    continue
                rec = {**rec, "group": g["group"], "readme": None}
            out.append(rec)
    return out


def sync(only: set[str] | None) -> None:
    DATA.mkdir(exist_ok=True)
    out_drivers = DATA / "drivers"
    readmes = DATA / "readme"
    readmes.mkdir(exist_ok=True)
    entries = load_registry()
    repos, drivers, owners, problems = {}, {}, {}, []
    jobs = []
    prev = None

    listed = {e["repo"].lower() for e in entries if e.get("repo")}
    expanded = []
    for e in entries:
        if not e.get("account"):
            expanded.append(e)
            continue
        if only and e["_key"] not in only:
            continue
        print(f"· {e['account']} (account)", file=sys.stderr)
        try:
            found = discover(e, listed)
            expanded += found
            listed |= {f["repo"].lower() for f in found}
            print(f"  {len(found)} driver repos not listed on their own", file=sys.stderr)
        except Exception as ex:  # keep everything the account listed last time
            failed(problems, e["_file"], e["account"], f"account discovery failed ({type(ex).__name__}: {ex})")
            if prev is None:
                prev = previous_index()
            kept = restore_previous(e, prev, repos, drivers, owners, jobs)
            print(f"  ! {e['account']}: {ex}; kept {kept} drivers from the published index", file=sys.stderr)

    dpath = ROOT / DISCOVER_FILE
    if dpath.exists() and (not only or "discover" in only):
        print("· topics (discover.yml)", file=sys.stderr)
        try:
            cfg = yaml.safe_load(dpath.read_text()) or {}
            followed = {e["account"].lower() for e in entries if e.get("account")}
            found = discover_topics(cfg, listed, followed)
            expanded += found
            listed |= {f["repo"].lower() for f in found}
            print(f"  {len(found)} tagged driver repos without an entry", file=sys.stderr)
        except Exception as ex:  # keep what the topics listed last time
            failed(problems, DISCOVER_FILE, "discover.yml", f"topic search failed ({type(ex).__name__}: {ex})")
            if prev is None:
                prev = previous_index()
            kept = restore_previous({"_file": DISCOVER_FILE}, prev, repos, drivers, owners, jobs)
            print(f"  ! topics: {ex}; kept {kept} drivers from the published index", file=sys.stderr)

    for e in expanded:
        full = e.get("repo") or e["_key"]
        if only and full not in only and e["_key"] not in only and e.get("_account") not in only:
            continue
        try:
            if e.get("_upload_dir"):
                print(f"· {full} (uploaded)", file=sys.stderr)
                collect_upload(e, repos, drivers, owners, problems, jobs)
                continue
            if e.get("catalog"):
                print(f"· {full} (catalog)", file=sys.stderr)
                if prev is None:
                    prev = previous_index()
                collect_catalog(e, prev, repos, drivers, owners, problems, jobs)
                continue
            if not e.get("repo"):
                print(f"· {full} (web)", file=sys.stderr)
                if prev is None:
                    prev = previous_index()
                collect_web(e, prev, repos, drivers, owners, problems, jobs)
                continue
            print(f"· {full}", file=sys.stderr)
            meta = api(f"/repos/{full}")
            if meta is None:
                failed(problems, e["_file"], full, "repository not found")
                if not e.get("_account"):  # a repo leaving an account doesn't remove the account
                    GONE.add(e["_file"])
                continue
            rels = releases_of(full)
            owner = meta["owner"]["login"]
            if owner not in owners:
                u = api(f"/users/{owner}") or {}
                owners[owner] = {"login": owner, "name": u.get("name"), "avatar": u.get("avatar_url"),
                                 "bio": u.get("bio"), "url": u.get("html_url"), "blog": u.get("blog"),
                                 "type": u.get("type")}
            lic = meta.get("license") or {}
            repo_rec = {
                "repo": full, "owner": owner, "name": meta["name"],
                "description": meta.get("description"), "url": meta["html_url"],
                "homepage": meta.get("homepage") or None, "stars": meta.get("stargazers_count", 0),
                "topics": meta.get("topics", []), "pushed_at": meta.get("pushed_at"),
                "license": lic.get("spdx_id") if lic.get("spdx_id") not in (None, "NOASSERTION") else None,
                "license_name": lic.get("name"), "archived": meta.get("archived", False),
                "categories": e.get("categories", []), "entry": e["_file"], "drivers": [],
                "releases": len(rels), "readme": None, "group": e.get("group"), "latest_tag": rels[0]["tag_name"] if rels else None,
                "source": "github", "host": f"github.com/{full}", "issues_url": meta["html_url"] + "/issues",
                "readme_url": f"{meta['html_url']}/blob/{rels[0]['tag_name']}/README.md" if rels else None,
            }
            repos[full] = repo_rec
            if e.get("logo"):
                try:
                    slug = full.replace("/", "__")
                    repo_rec["logo"] = "repo-logos/" + write_logo(e["logo"], DATA / "repo-logos", slug)
                except (ValueError, urllib.error.URLError) as ex:
                    problems.append(f"{full}: {ex}")

            for rel in rels:
                ch = channel_for(e, rel)
                pdfs = [a for a in rel["assets"] if a["name"].lower().endswith(".pdf")]
                for a in rel["assets"]:
                    if not a["name"].lower().endswith(".c4z"):
                        continue
                    rule = match_rule(e, a["name"])
                    if rule is None:
                        continue
                    # the same file name can come from several repos; ids are settled after collection
                    d = drivers.setdefault((full, a["name"]), {
                        "id": None, "filename": a["name"], "repo": full, "owner": owner,
                        "categories": e.get("categories", []),
                        "works_with": rule.get("works_with", []),
                        "requires": rule.get("requires", e.get("requires", [])),
                        "versions": [], "_pdfs": pdfs,
                        "_logo": rule.get("logo"), "_logo_fallback": e.get("logo"),
                    })
                    d["versions"].append({
                        "tag": rel["tag_name"], "title": rel.get("name") or rel["tag_name"],
                        "channel": ch, "published": rel.get("published_at"),
                        "notes_html": clean_html(rel.get("body_html") or ""),
                        "url": a["browser_download_url"], "size": a["size"],
                        "sha256": (a.get("digest") or "").removeprefix("sha256:") or None,
                        "downloads": a.get("download_count", 0),
                        "release_url": rel["html_url"],
                        # everything else attached to the release (bundle zips, manuals)
                        "extras": [{"name": x["name"], "url": x["browser_download_url"], "size": x["size"]}
                                   for x in rel["assets"] if not x["name"].lower().endswith(".c4z")
                                   and x["name"].lower().rsplit(".", 1)[-1] in ("zip", "pdf", "txt", "md")],
                    })
                    if len(d["versions"]) == 1:
                        jobs.append(d)

            if rels:
                try:
                    repo_rec["readme"] = readme_for(full, rels[0]["tag_name"])
                except urllib.error.HTTPError as ex:
                    failed(problems, e["_file"], full, f"README fetch failed ({ex.code})")
            else:
                problems.append(f"{full}: no releases yet")
        except Exception as ex:  # one entry failing never stops the run
            failed(problems, e["_file"], full, f"sync failed ({type(ex).__name__}: {ex})")
            if prev is None:
                prev = previous_index()
            kept = restore_previous(e, prev, repos, drivers, owners, jobs)
            print(f"  ! {full}: {ex}; kept {kept} drivers from the published index", file=sys.stderr)

    def inspect_safe(d):
        try:
            return inspect(d)
        except Exception as ex:
            entry = repos.get(d["repo"], {}).get("entry", d["repo"])
            failed(problems, entry, d["repo"], f"{d['filename']} couldn't be read ({type(ex).__name__}: {ex})")
            for k in ("_path", "_logo", "_logo_fallback", "_pdfs", "_catalog", "_restored"):
                d.pop(k, None)
            for v in d["versions"]:
                v.pop("_role", None), v.pop("_driver_version", None)
            if d.get("icon") and not (out_drivers / d["id"] / d["icon"]).is_file():
                d["icon"] = None
            d.setdefault("name", d["filename"][:-4])
            d.setdefault("proxies", [])
            d["unread"] = d.get("unread") or "failed"
            return d

    def inspect(d):
        latest = d["versions"][0]
        sha = latest["sha256"]
        out = out_drivers / d["id"]
        if out.exists():
            shutil.rmtree(out)
        out.mkdir(parents=True)
        path = None
        restored = d.pop("_restored", False)
        for k in ("unread", "issues", "invalid"):  # a restored driver is read again
            d.pop(k, None)
        if d.get("_path"):
            path = Path(d.pop("_path"))
        elif restored and not latest.get("url"):
            raise ValueError("no download link for the newest version")
        elif d.pop("_catalog", False):
            try:
                path = fetch_catalog_file(latest["url"], sha)
            except (Blocked, ValueError, urllib.error.URLError, TimeoutError) as ex:
                # listed from the catalog alone until the file can be downloaded
                d["unread"] = "blocked" if isinstance(ex, Blocked) else str(ex)
                role, fallback_name = latest.get("_role"), d["filename"][:-4].replace("_", " ").replace("-", " ")
                d.setdefault("name", role if role and role != "Device" else fallback_name.title())
                d.setdefault("version", latest.get("_driver_version"))
                d.setdefault("proxies", [])
        else:
            path = download(latest["url"], CACHE / "c4z" / d["repo"] / latest["tag"] / d["filename"], sha)
        for v in d["versions"]:
            v.pop("_role", None), v.pop("_driver_version", None)
        if path is not None:
            latest["sha256"] = latest["sha256"] or _sha256(path)
            try:
                d.update(inspect_c4z(path, out))
            except (ValueError, zipfile.BadZipFile) as ex:
                d["issues"] = [str(ex)]
                d["invalid"] = True
        latest["driver_version"] = d.get("version")
        if latest["tag"] is None:
            # a file at a fixed link has no tag; name the version after driver.xml
            tag = f"v{d['version']}" if d.get("version") is not None else latest["sha256"][:7]
            if any(v["tag"] == tag for v in d["versions"][1:]):
                tag += f" ({latest['sha256'][:7]})"
            latest["tag"] = latest["title"] = tag
        # a driver rule's logo replaces the .c4z icon; the entry's logo fills in when there is none
        logo, fallback = d.pop("_logo"), d.pop("_logo_fallback")
        spec = logo or (fallback if not d.get("icon") else None)
        if spec:
            try:
                if d.get("icon"):
                    (out / d["icon"]).unlink(missing_ok=True)
                d["icon"] = write_logo(spec, out, "icon")
                d["icon_source"] = "registry"
            except (ValueError, urllib.error.URLError) as ex:
                d.setdefault("issues", []).append(str(ex))
        # release PDFs named after the driver ("WLED.Segment.Documentation.pdf")
        want = _norm(d.get("name") or d["id"])
        pdfs = d.pop("_pdfs", [])
        for p in pdfs:
            stem = _norm(p["name"].rsplit(".pdf", 1)[0].replace("Documentation", ""))
            if stem == want or (len(pdfs) == 1 and len([x for x in drivers.values() if x["repo"] == d["repo"]]) == 1):
                d.setdefault("doc", {"html": None, "text": None, "files": []})["files"].append(
                    {"name": p["name"], "href": p["browser_download_url"], "kind": "PDF"})
        return d

    # Director tells drivers apart by file name. When two repos ship the same name, the one
    # published first keeps the plain id and the others get "<owner>--<name>".
    by_file: dict[str, list[dict]] = {}
    for d in drivers.values():
        by_file.setdefault(d["filename"], []).append(d)
    for same in by_file.values():
        same.sort(key=lambda x: x["versions"][-1]["published"] or "")
        for k, d in enumerate(same):
            stem = d["filename"][:-4]
            d["id"] = stem if k == 0 else f"{d['owner']}--{stem}"
    for same in by_file.values():
        for d in same:
            d["same_filename"] = [x["id"] for x in same if x is not d]
    drivers = {d["id"]: d for d in drivers.values()}

    with ThreadPoolExecutor(8) as pool:
        for d in pool.map(inspect_safe, jobs):
            print(f"  ✓ {d['repo']}  {d['filename']}  v{d.get('version')}", file=sys.stderr)
    unread = [d for d in drivers.values() if d.get("unread")]
    for e in entries:
        if e.get("catalog"):
            mine = [d for d in unread if d["repo"].split("/")[0] == e["_key"].split("/")[0]]
            if mine:
                why = ("its download links answer with a bot check" if all(d["unread"] == "blocked" for d in mine)
                       else mine[0]["unread"])
                problems.append(f"{e['_key']}: {len(mine)} drivers listed without reading their files ({why})")

    # a file was renamed when a newer file in the same repo carries the same driver name
    # (repos that release each driver separately keep all of them)
    def when(x):
        return x["versions"][0]["published"] or ""

    for d in drivers.values():
        name = (d.get("name") or "").lower()
        d["retired"] = bool(name) and any(
            o["repo"] == d["repo"] and o["id"] != d["id"] and (o.get("name") or "").lower() == name
            and when(o) > when(d) for o in drivers.values())

    for d in drivers.values():
        repos[d["repo"]]["drivers"].append(d["id"])
        # resolve dependency names: a file stem in the same repo, then any id, then a driver name
        by_name = {x.get("name"): x["id"] for x in drivers.values()}
        own = {x["filename"][:-4]: x["id"] for x in drivers.values() if x["repo"] == d["repo"]}

        def resolve(ref):
            return own.get(ref) or (ref if ref in drivers else by_name.get(ref, ref))

        d["requires"] = [resolve(r) for r in d["requires"]]
        d["works_with"] = [resolve(r) for r in d["works_with"]]
    for full, r in repos.items():
        if r["readme"] is not None:
            slug = full.replace("/", "__")
            (readmes / f"{slug}.html").write_text(r["readme"])
            r["readme"] = f"readme/{slug}.html"
        r["drivers"].sort()

    index = {
        "schema": 1,
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "owners": owners,
        "repos": repos,
        "drivers": sorted(drivers.values(), key=lambda d: (d.get("name") or d["id"]).lower()),
        "tools": (collect_tools(prev if prev is not None else previous_index(), problems) if not only
                  else (prev if prev is not None else previous_index()).get("tools", [])),
        "problems": problems,
    }
    (DATA / "index.json").write_text(json.dumps(index, indent=1))
    (DATA / "failures.json").write_text(json.dumps(FAILURES, indent=1))
    (DATA / "gone.json").write_text(json.dumps(sorted(GONE & set(FAILURES))))
    print(f"{len(drivers)} drivers from {len(repos)} repos; {len(problems)} problems", file=sys.stderr)
    for p in problems:
        print(f"  ! {p}", file=sys.stderr)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("repos", nargs="*", help="only these owner/repo entries")
    a = ap.parse_args()
    sync(set(a.repos) or None)

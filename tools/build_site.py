#!/usr/bin/env python3
"""Render data/index.json into a static site in public/."""
from __future__ import annotations

import argparse
import html
import json
import re
import shutil
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup

ROOT = Path(__file__).resolve().parent.parent
REGISTRY_REPO = "openc4drivers/openc4drivers.github.io"
DATA = ROOT / "data"
OUT = ROOT / "public"

# cable-jacket colors per category
WIRE = {
    "lighting": "#E8B10C", "av": "#7A45D8", "climate": "#D9531E", "security": "#C8303F",
    "sensors": "#23925E", "integration": "#2C6BD8", "utility": "#6E7781", "power": "#9A5A1C",
    "ui": "#0F9AA8", "cameras": "#4F55C9", "io": "#8C7A12", "shades": "#3B8B78",
    "home-assistant": "#1AA6DB",
}
# Control4's built-in proxies as plain device types; anything else is a driver's own proxy and stays hidden
DEVICE_TYPES = {
    "light_v2": "Light", "light": "Light", "fan": "Fan", "blind": "Shade", "blindV2": "Shade",
    "thermostatV2": "Thermostat", "thermostat": "Thermostat", "pool": "Pool",
    "lock": "Lock", "securitypanel": "Security panel", "camera": "Camera",
    "doorstation": "Door station", "intercom": "Intercom", "garage_door": "Garage door",
    "media_player": "Media player", "media_service": "Media service", "avswitch": "AV switch",
    "receiver": "Receiver", "amplifier": "Amplifier", "tv": "TV", "projector": "Projector",
    "cable": "Cable box", "satellite": "Satellite", "tuner": "Tuner", "dvd": "Disc player",
    "bluray": "Disc player", "screen": "Projector screen", "audio_zone": "Audio zone",
    "uibutton": "Navigator button", "keypad_proxy": "Keypad", "controller": "Controller",
    "relaysingle_relay": "Relay", "relaysingle_garage_door": "Garage door",
    "contactsingle": "Contact sensor", "contactsingle_motionsensor": "Motion sensor", "contactsingle_doorcontactsensor": "Door sensor",
    "contactsingle_windowcontactsensor": "Window sensor", "contactsingle_smokedetector": "Smoke detector",
    "contactsingle_carbonmonoxidedetector": "CO detector", "contactsingle_waterdetector": "Water sensor",
    "contactsingle_doorbell": "Doorbell", "contactsingle_temperature": "Temperature sensor",
}


def type_slug(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")


def device_types(proxies: list[str]) -> list[dict]:
    out = []
    for p in proxies:
        label = DEVICE_TYPES.get(p)
        if not label and p.startswith("contactsingle_"):
            label = "Contact sensor"
        if label and label not in [t["label"] for t in out]:
            out.append({"label": label, "slug": type_slug(label)})
    return out


CATEGORY_NAMES = {
    "av": "Audio & video", "ui": "Navigator UI", "io": "I/O modules", "home-assistant": "Home Assistant",
}


def cat_name(c: str) -> str:
    return CATEGORY_NAMES.get(c, c.replace("-", " ").capitalize())


def human_size(n: int | None) -> str:
    if not n:
        return "–"
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def date(s: str | None, fmt: str = "%b %-d, %Y") -> str:
    if not s:
        return ""
    return datetime.fromisoformat(s.replace("Z", "+00:00")).strftime(fmt)


class Site:
    def __init__(self, local: bool, base: str):
        self.local = local
        self.base = base
        self.env = Environment(loader=FileSystemLoader(ROOT / "templates"),
                               autoescape=select_autoescape(), trim_blocks=True, lstrip_blocks=True)
        self.env.filters.update(size=human_size, date=date, cat_name=cat_name)
        self.env.globals.update(wire=lambda c: WIRE.get(c, "#6E7781"), cat_name=cat_name, registry_repo=REGISTRY_REPO,
                                issues=f"https://github.com/{REGISTRY_REPO}/issues/new")

    def render(self, path: str, template: str, **ctx):
        """path is site-relative, e.g. 'drivers/wled/'. Links are made relative to it."""
        depth = path.count("/") if path.endswith("/") else path.count("/")
        root = "../" * depth if self.local else self.base

        def url(p: str = "") -> str:
            if p.startswith(("https://", "http://")):
                return p
            if self.local and (p == "" or p.endswith("/")):
                p += "index.html"
            return root + p

        ctx.update(url=url, page_path=path, local=self.local)
        out = OUT / (path + "index.html" if path.endswith("/") or path == "" else path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(self.env.get_template(template).render(**ctx))


def row(d: dict, repos: dict) -> dict:
    """Compact record used for list rows and client-side search."""
    latest = d["versions"][0]
    r = repos[d["repo"]]
    return {
        "id": d["id"], "name": d.get("name") or d["id"], "filename": d["filename"],
        "owner": d["owner"], "repo": d["repo"], "repo_name": r["name"],
        "manufacturer": d.get("manufacturer"), "model": d.get("model"),
        "proxies": d.get("proxies", []), "types": device_types(d.get("proxies", [])),
        "categories": d.get("categories", []),
        "tag": latest["tag"], "published": latest["published"], "channel": latest["channel"],
        "license": r["license"], "encrypted": d.get("encrypted", False),
        "icon": f"drivers/{d['id']}/{d['icon']}" if d.get("icon") else None,
        "description": r.get("description") or "", "retired": d.get("retired", False),
        "download": latest["url"], "size": latest["size"], "stars": r.get("stars", 0),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--local", action="store_true", help="links end in index.html (file:// browsing)")
    ap.add_argument("--base", default="/", help="URL prefix when hosted, e.g. /registry/")
    a = ap.parse_args()

    ix = json.loads((DATA / "index.json").read_text())
    repos, owners = ix["repos"], ix["owners"]
    drivers = {d["id"]: d for d in ix["drivers"]}
    for r in repos.values():
        r["readme_html"] = Markup((DATA / r["readme"]).read_text()) if r.get("readme") else None

    if OUT.exists():
        shutil.rmtree(OUT)
    shutil.copytree(ROOT / "static", OUT / "static")

    if (DATA / "repo-logos").exists():
        shutil.copytree(DATA / "repo-logos", OUT / "repo-logos")
    site = Site(a.local, a.base)
    all_rows = {d["id"]: row(d, repos) for d in ix["drivers"]}
    rows = sorted((r for r in all_rows.values() if not r["retired"]),
                  key=lambda r: (-r["stars"], r["name"].lower()))
    rows_by_id = {r["id"]: r for r in rows}

    def parent_of(did: str) -> str | None:
        d = drivers[did]
        nxt = next(iter(d.get("requires") or d.get("works_with") or []), None)
        return nxt if nxt in rows_by_id and nxt != did else None

    # a project listed as one group: drivers with no parent of their own go under its main driver
    def main_driver(key: str, r: dict) -> str | None:
        ids = [i for i in r["drivers"] if i in rows_by_id and parent_of(i) is None]
        if len(ids) < 2:
            return None
        g = r.get("group")
        named = [i for i in ids if isinstance(g, str) and drivers[i]["filename"] == g]
        if named:
            return named[0]
        # hubs first (controller, gateway…), then the name closest to the project's; the plain
        # name beats its variants ("Notifications" over "Notifications (Motion)"), then the bigger file
        words = lambda x: set(re.findall(r"[a-z0-9]+", re.sub(r"\(.*?\)", "", (x or "").lower())))
        want = words(r["name"]) | words(key.split("/")[-1].replace("-", " "))
        hub = re.compile(r"\b(controller|coordinator|master|gateway|bridge|hub|server)\b", re.I)

        def rank(i):
            n = rows_by_id[i]["name"]
            return (bool(hub.search(re.sub(r"\(.*?\)", "", n))), len(words(n) & want), "(" not in n, rows_by_id[i]["size"] or 0, i)

        return max(ids, key=rank)

    project_main = {k: m for k, r in repos.items() if r.get("group") and (m := main_driver(k, r))}

    # families: a driver belongs under the first driver it requires or works with (or its project's
    # main driver), followed to the top (HA Light -> HA Coordinator, esphome_fan -> esphome)
    def family_root(did: str) -> tuple[str, bool]:
        seen, by_project = {did}, False
        while True:
            nxt = parent_of(did)
            if nxt is None:
                m = project_main.get(drivers[did]["repo"])
                nxt = m if m and m != did else None
                by_project = by_project or nxt is not None
            if nxt is None or nxt in seen:
                return did, by_project
            seen.add(nxt)
            did = nxt

    members = defaultdict(list)
    for r in rows:
        r["family"], r["family_via_project"] = family_root(r["id"])
        if r["family"] != r["id"]:
            members[r["family"]].append(r)
    for r in rows:
        r["family_size"] = len(members[r["id"]])
        # siblings in a project are "more drivers"; drivers that need the parent are "add-on drivers"
        r["family_kind"] = "more" if any(m["family_via_project"] for m in members[r["id"]]) else "addon"
        if not r["icon"] and r["family"] != r["id"]:
            r["icon"] = rows_by_id[r["family"]]["icon"]
    for r in rows:
        # no icon of its own or from its family: the author's picture
        o = owners.get(r["owner"]) or {}
        r["icon"] = r["icon"] or o.get("logo") or o.get("avatar")

    def short_name(child: dict, root: dict) -> str:
        """'ESPHome Fan (1 Speed)' under 'ESPHome' -> 'Fan (1 Speed)'; 'HA Light' under 'HA Coordinator' -> 'Light'."""
        a, b = child["name"].split(), root["name"].split()
        k = 0
        while k < min(len(a) - 1, len(b)) and a[k].lower() == b[k].lower():
            k += 1
        return " ".join(a[k:])

    def parts_of(root: dict, kids: list[dict]) -> list[dict]:
        """Members under a parent, with variants ('Fan (1 Speed)', 'Fan (2 Speed)') merged."""
        out: dict[str, dict] = {}
        for c in kids:
            name = short_name(c, root)
            base = re.sub(r"\s*\(.*\)\s*$", "", name) or name
            part = out.setdefault(base, {"name": base, "members": []})
            part["members"].append({**c, "short": name})
        parts = []
        for part in out.values():
            m = part["members"]
            if len(m) == 1:
                part["name"] = m[0]["short"]
            parts.append({
                "name": part["name"], "n": len(m), "id": m[0]["id"], "members": m,
                "search": " ".join(x["name"] + " " + x["filename"] + " " + " ".join(x["proxies"])
                                   + " " + " ".join(t["label"] for t in x["types"]) for x in m).lower(),
                "cats": " ".join(sorted({c for x in m for c in x["categories"]})),
            })
        return sorted(parts, key=lambda p: p["name"].lower())

    def group(rs: list[dict]) -> list[dict]:
        """Nest each driver under its family root when the root is in the same list."""
        ids = {r["id"] for r in rs}
        return [{"row": r, "parts": parts_of(r, [c for c in rs if c["family"] == r["id"] and c["id"] != r["id"]])}
                for r in rs if r["family"] == r["id"] or r["family"] not in ids]

    site.env.filters["group"] = group

    cats, proxies, by_owner = defaultdict(list), defaultdict(list), defaultdict(list)
    for r in rows:
        for c in r["categories"]:
            cats[c].append(r)
        for t in r["types"]:
            proxies[t["slug"]].append(r)
        by_owner[r["owner"]].append(r)
    cat_list = sorted(cats.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    type_labels = {t["slug"]: t["label"] for r in rows for t in r["types"]}
    proxy_list = sorted(((type_labels[k], k, v) for k, v in proxies.items()), key=lambda x: (-len(x[2]), x[0]))
    live_repos = sorted((r for r in repos.values()), key=lambda r: (r["owner"].lower(), r["name"].lower()))

    stats = {"drivers": len(rows), "repos": len([r for r in repos.values() if r["drivers"]]),
             "authors": len(by_owner), "generated": ix["generated"]}
    search_json = Markup(json.dumps(rows).replace("</", "<\\/"))

    site.render("", "home.html", rows=rows, cats=cat_list, stats=stats, search_json=search_json,
                recent=sorted(rows, key=lambda r: r["published"] or "", reverse=True)[:6])
    site.render("drivers/", "drivers.html", rows=rows, cats=cat_list, stats=stats, search_json=search_json)

    for d in ix["drivers"]:
        src = DATA / "drivers" / d["id"]
        dest = OUT / "drivers" / d["id"]
        if src.exists():
            shutil.copytree(src, dest, dirs_exist_ok=True)
        r = repos[d["repo"]]
        doc = d.get("doc") or {}
        me = rows_by_id.get(d["id"])
        root_id = me["family"] if me else d["id"]
        family = members.get(root_id, [])
        in_family = {x["id"] for x in family} | {root_id}
        d["types"] = device_types(d.get("proxies", []))
        site.render(f"drivers/{d['id']}/", "driver.html", d=d, me=me or all_rows[d["id"]], repo=r,
                    owner=owners[d["owner"]],
                    doc_html=Markup(doc.get("html") or ""), doc=doc,
                    family_root=rows_by_id.get(root_id) if root_id != d["id"] else None,
                    family=[x for x in family if x["id"] != d["id"]],
                    family_parts=parts_of(rows_by_id.get(root_id) or all_rows[d["id"]],
                                          [x for x in family if x["id"] != d["id"]]),
                    siblings=[rows_by_id[i] for i in r["drivers"] if i in rows_by_id and i not in in_family],
                    requires=[drivers.get(i) or {"id": i, "missing": True} for i in d.get("requires", [])],
                    same_filename=[drivers[i] for i in d.get("same_filename", []) if i in drivers],
                    notes={v["tag"]: Markup(v["notes_html"]) for v in d["versions"]})

    for r in repos.values():
        site.render(f"repos/{r['repo']}/", "repo.html", r=r, owner=owners[r["owner"]],
                    rows=[rows_by_id[i] for i in r["drivers"] if i in rows_by_id],
                    retired=[drivers[i] for i in r["drivers"] if drivers[i].get("retired")])
    site.render("repos/", "repos.html", repos=live_repos, owners=owners)

    for login, o in owners.items():
        site.render(f"authors/{login}/", "author.html", o=o, rows=by_owner[login],
                    repos=[r for r in live_repos if r["owner"] == login])
    site.render("authors/", "authors.html",
                owners=sorted(owners.values(), key=lambda o: -len(by_owner[o["login"]])), by_owner=by_owner,
                repos=live_repos)

    for c, rs in cat_list:
        site.render(f"categories/{c}/", "facet.html", kind="category", key=c, title=cat_name(c), rows=rs)
    for label, slug, rs in proxy_list:
        raw = sorted({p for r in rs for p in r["proxies"] if DEVICE_TYPES.get(p) == label
                      or (label == "Contact sensor" and p.startswith("contactsingle_"))})
        site.render(f"types/{slug}/", "facet.html", kind="type", key=slug, title=label, rows=rs, raw=raw)
    site.render("browse/", "browse.html", cats=cat_list, types=proxy_list, owners=owners, by_owner=by_owner)
    site.render("add/", "add.html", stats=stats, all_cats=list(WIRE))

    tools = ix.get("tools", [])
    tool_groups: dict[str, list[dict]] = {}
    for t in tools:
        tool_groups.setdefault(t["group"], []).append(t)
    for t in tools:
        readme = Markup((DATA / t["readme"]).read_text()) if t.get("readme") else None
        site.render(f"tools/{t['repo']}/", "tool.html", t=t, readme_html=readme,
                    related=[x for x in tool_groups[t["group"]] if x is not t])
    site.render("tools/", "tools.html", groups=list(tool_groups.items()))
    site.render("404.html", "404.html")

    api = OUT / "api" / "v1"
    (api / "drivers").mkdir(parents=True)
    pub = {k: v for k, v in ix.items() if k != "problems"}
    for r in pub["repos"].values():
        r.pop("readme_html", None)
    (api / "index.json").write_text(json.dumps(pub))
    (api / "search.json").write_text(json.dumps(rows))
    for d in ix["drivers"]:
        (api / "drivers" / f"{d['id']}.json").write_text(json.dumps(d))
    print(f"built {len(rows)} driver pages → {OUT}")


if __name__ == "__main__":
    main()

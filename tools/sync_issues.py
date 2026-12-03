#!/usr/bin/env python3
"""Open an issue for each registry entry whose sync failed twice in a row, and close it
once a sync works again. With --run-failed, report that the whole sync run failed."""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = os.environ.get("GITHUB_REPOSITORY", "openc4drivers/openc4drivers.github.io")
TOKEN = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
RUN = (f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{REPO}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
       if os.environ.get("GITHUB_RUN_ID") else None)
LABEL = "sync-failure"
STREAK = ROOT / "cache" / "failure-streak.json"
RUN_TITLE = "Sync run failed"
TRIES = 2  # a one-off network blip doesn't open an issue


def gh(method: str, path: str, body: dict | None = None):
    req = urllib.request.Request(f"https://api.github.com/repos/{REPO}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None, headers={
                                     "Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json",
                                     "User-Agent": "openc4drivers-registry", "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read()
    return json.loads(data) if data else None


def open_issues() -> dict[str, dict]:
    out, page = {}, 1
    while True:
        batch = gh("GET", f"/issues?state=open&labels={LABEL}&per_page=100&page={page}")
        out.update({i["title"]: i for i in batch if "pull_request" not in i})
        if len(batch) < 100:
            return out
        page += 1


def ensure_label() -> None:
    try:
        gh("POST", "/labels", {"name": LABEL, "color": "C8303F",
                               "description": "The scheduled sync couldn't refresh an entry"})
    except urllib.error.HTTPError as e:
        if e.code != 422:  # 422: it exists
            raise


def title_for(entry: str) -> str:
    return f"Sync failed: {entry}"


def report(failures: dict[str, list[str]]) -> None:
    streak = json.loads(STREAK.read_text()) if STREAK.exists() else {}
    streak = {k: streak.get(k, 0) + 1 for k in failures}
    STREAK.parent.mkdir(parents=True, exist_ok=True)
    STREAK.write_text(json.dumps(streak))
    issues = open_issues()
    ran = f"\n\nRun: {RUN}" if RUN else ""
    for entry, msgs in failures.items():
        t = title_for(entry)
        if t in issues or streak[entry] < TRIES:
            continue
        ensure_label()
        body = (f"The scheduled sync couldn't refresh [`{entry}`](../blob/main/{entry}) in {streak[entry]} runs in a row. "
                "The site keeps listing what it had from the last good sync.\n\n"
                + "\n".join(f"- {m}" for m in msgs) + ran
                + "\n\nThis issue closes itself when a sync works again.")
        i = gh("POST", "/issues", {"title": t, "body": body, "labels": [LABEL]})
        print(f"opened #{i['number']}: {t}")
    for t, i in issues.items():
        entry = t.removeprefix("Sync failed: ")
        if t == RUN_TITLE or (t.startswith("Sync failed: ") and entry not in failures):
            gh("POST", f"/issues/{i['number']}/comments", {"body": f"The sync worked again.{ran}"})
            gh("PATCH", f"/issues/{i['number']}", {"state": "closed", "state_reason": "completed"})
            print(f"closed #{i['number']}: {t}")


def run_failed() -> None:
    issues = open_issues()
    if RUN_TITLE in issues:
        gh("POST", f"/issues/{issues[RUN_TITLE]['number']}/comments", {"body": f"Failed again: {RUN}"})
        return
    ensure_label()
    gh("POST", "/issues", {"title": RUN_TITLE, "labels": [LABEL], "body":
        f"The scheduled sync stopped before publishing, so the site wasn't updated.\n\nRun: {RUN}\n\n"
        "This issue closes itself when a sync works again."})


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--run-failed", action="store_true")
    a = ap.parse_args()
    if not TOKEN:
        sys.exit("GH_TOKEN is not set")
    if a.run_failed:
        run_failed()
    else:
        f = ROOT / "data" / "failures.json"
        report(json.loads(f.read_text()) if f.exists() else {})


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Open an issue for each registry entry whose sync failed twice in a row, and close it
once a sync works again. When the entry's repository or every download link is gone, also open a
pull request that removes the entry. With --run-failed, report that the whole sync run failed."""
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
MAINTAINER = os.environ.get("MAINTAINER", "The1TrueJoe")  # assigned so they get notified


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


def removal_pr(entry: str, issue: int) -> str | None:
    """Open (or find) a pull request deleting a gone entry; returns its URL."""
    branch = "remove/" + entry.removeprefix("registry/").removesuffix(".yml").replace("/", "--")
    owner = REPO.split("/")[0]
    found = gh("GET", f"/pulls?state=open&head={owner}:{branch}")
    if found:
        return found[0]["html_url"]
    main = gh("GET", "/git/ref/heads/main")["object"]["sha"]
    try:
        gh("POST", "/git/refs", {"ref": f"refs/heads/{branch}", "sha": main})
    except urllib.error.HTTPError as e:
        if e.code != 422:  # 422: the branch is left over from before
            raise
    try:  # only repo and web entries can be gone; uploads live here
        f = gh("GET", f"/contents/{entry}?ref={branch}")
        gh("DELETE", f"/contents/{entry}", {"message": f"Remove {entry}: it no longer exists", "sha": f["sha"], "branch": branch})
    except urllib.error.HTTPError as e:
        if e.code != 404:  # 404: deleted on the branch already
            raise
    pr = gh("POST", "/pulls", {"title": f"Remove {entry}", "head": branch, "base": "main", "body":
            f"The sync found that this entry's repository or download links no longer exist (#{issue}), "
            f"so its drivers are already off the site. Merging this removes the entry.\n\nCloses #{issue}."})
    gh("POST", f"/issues/{pr['number']}/assignees", {"assignees": [MAINTAINER]})
    try:  # pull requests opened with the workflow token don't start workflows; start the check by hand
        gh("POST", "/actions/workflows/pr-check.yml/dispatches", {"ref": branch, "inputs": {"pr": str(pr["number"])}})
    except urllib.error.HTTPError as e:
        print(f"couldn't start the check on #{pr['number']}: {e}")
    print(f"opened #{pr['number']}: Remove {entry}")
    return pr["html_url"]


def report(failures: dict[str, list[str]], gone: set[str]) -> None:
    streak = json.loads(STREAK.read_text()) if STREAK.exists() else {}
    streak = {k: streak.get(k, 0) + 1 for k in failures}
    STREAK.parent.mkdir(parents=True, exist_ok=True)
    STREAK.write_text(json.dumps(streak))
    issues = open_issues()
    ran = f"\n\nRun: {RUN}" if RUN else ""
    for entry, msgs in failures.items():
        t = title_for(entry)
        if streak[entry] < TRIES:
            continue
        if t in issues:
            i = issues[t]
        else:
            ensure_label()
            kept = ("Its repository or download links no longer exist, so its drivers are off the site."
                    if entry in gone else "The site keeps listing what it had from the last good sync.")
            body = (f"The scheduled sync couldn't refresh [`{entry}`](../blob/main/{entry}) in {streak[entry]} runs in a row. "
                    f"{kept}\n\n" + "\n".join(f"- {m}" for m in msgs) + ran
                    + "\n\nThis issue closes itself when a sync works again.")
            i = gh("POST", "/issues", {"title": t, "body": body, "labels": [LABEL], "assignees": [MAINTAINER]})
            print(f"opened #{i['number']}: {t}")
        if entry in gone and "removal-pr" not in [x["name"] for x in i.get("labels", [])]:
            url = removal_pr(entry, i["number"])
            gh("POST", f"/issues/{i['number']}/comments", {"body": f"{url} removes this entry."})
            gh("POST", f"/issues/{i['number']}/labels", {"labels": ["removal-pr"]})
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
    gh("POST", "/issues", {"title": RUN_TITLE, "labels": [LABEL], "assignees": [MAINTAINER], "body":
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
        f, g = ROOT / "data" / "failures.json", ROOT / "data" / "gone.json"
        report(json.loads(f.read_text()) if f.exists() else {}, set(json.loads(g.read_text())) if g.exists() else set())


if __name__ == "__main__":
    main()

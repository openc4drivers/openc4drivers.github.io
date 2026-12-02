# Open C4 Drivers

A static, browsable index of open-source Control4 drivers published on GitHub.

- `registry/<owner>/<repo>.yml` lists each source repository (which `.c4z` assets, categories, dependencies).
- `tools/sync.py` reads the releases of every listed repo, inspects each `.c4z` (driver.xml, icon, bundled docs, encryption), renders the README at the release tag, and writes `data/index.json`.
- `tools/build_site.py` turns that into a static site in `public/`, plus the JSON API under `public/api/v1/`.

## Build locally

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python tools/sync.py          # uses `gh auth token` for the GitHub API
.venv/bin/python tools/build_site.py    # --base /repo-name/ when hosted under a path
python3 -m http.server 8765 --directory public
```

`cache/` keeps API responses (ETag) and downloaded `.c4z` files; `data/` and `public/` are generated.

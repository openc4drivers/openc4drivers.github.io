# Open C4 Drivers

A static, browsable index of open-source Control4 drivers published on GitHub or at fixed download links elsewhere.

- `registry/<owner>/<repo>.yml` lists each source repository (which `.c4z` assets, categories, dependencies).
- Drivers hosted outside GitHub get an entry without `repo:`; each driver is a fixed https link, and a new file at the link becomes a new version:

  ```yaml
  name: My Driver Pack
  author: Jane Doe
  homepage: https://gitlab.com/jane/c4-drivers
  source: https://gitlab.com/jane/c4-drivers   # optional
  readme: https://gitlab.com/jane/c4-drivers/-/raw/main/README.md   # optional, Markdown or HTML
  license: MIT                                  # optional
  categories: [lighting]
  drivers:
    - url: https://gitlab.com/jane/c4-drivers/-/raw/main/dist/my_light.c4z
      # file: my_light.c4z   when the link doesn't end in the file name
  ```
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

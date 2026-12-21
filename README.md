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
- `registry/<account>/_account.yml` follows a whole GitHub user or organization: every public repo of theirs with a `.c4z` attached to a release is listed on each sync, so a new driver repo shows up without a new entry. A repo with its own `registry/<account>/<repo>.yml` keeps that entry (use one to set categories, dependencies or asset rules); others get the account's defaults.

  ```yaml
  account: finitelabs
  categories: []          # optional, for repos without their own entry
  skip: [some-repo]       # optional, never list these
  # forks: true           # forks are left out unless this is set
  ```
- `discover.yml` lists GitHub topics (`control4`, `control4-driver`, `driverworks`). Every public repo with one of them and a `.c4z` attached to a release is listed on each sync, so authors only have to tag their repo; tagged repos with no driver release aren't. Repos with an entry, or under a followed account, keep it. `skip:` leaves out a repo or a whole owner. Repos found this way or through an account get a category guessed from their name, description and topics until they have an entry.
- Drivers uploaded to the registry live in `registry/<author>/<name>/` (`entry.yml`, the `.c4z` files, an optional `README.md`); each commit of a file is a version.
- A site with its own driver catalog gets one entry with `catalog:`, a JSON list of items (`slug`, `name`, `category`, `screenshots`, and `versions` with `notes` and `files` carrying `originalName`, `sha256` and `url`). Every item becomes a project on each sync, so new drivers and versions show up without a new entry. See `registry/denoftechnology/catalog.yml`. A file is read once it downloads and matches the catalog's sha256; until then the driver is listed from the catalog alone.
- `tools.yml` lists the Tools page: open-source Control4 software that isn't a driver (programming, driver development, integrations), in groups. Each sync reads the repo's details and README.
- Every change to `main`, uploads included, goes through a pull request.
- `tools/sync.py` reads the releases of every listed repo, inspects each `.c4z` (driver.xml, icon, bundled docs, encryption), renders the README at the release tag, and writes `data/index.json`.
- One entry failing (GitHub down, a link gone) never stops the sync: that entry keeps what the last published index listed, and `tools/sync_issues.py` opens a `sync-failure` issue after two failed runs in a row and closes it once a sync works again. When the repository or every download link no longer exists, it also opens a pull request removing the entry.
- Submissions come in as issues (Add page → issue form); the Issues workflow checks them and opens the pull request, so nobody has to fork. On every entry pull request, `Check entries` runs the real sync on the changed entries and comments a preview of everything the site will list (`tools/preview.py`). Pull requests opened by workflows start that check by hand (`workflow_dispatch`), since GitHub doesn't start workflows for them. New issues and entry pull requests are assigned to the maintainer.
- Bundled driver docs that run JavaScript (often a small React app) are copied as they are and shown in a sandboxed frame; other HTML docs are sanitized and shown inline.
- `tools/build_site.py` turns that into a static site in `public/`, plus the JSON API under `public/api/v1/`.

## Build locally

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python tools/sync.py          # uses `gh auth token` for the GitHub API
.venv/bin/python tools/build_site.py    # --base /repo-name/ when hosted under a path
python3 -m http.server 8765 --directory public
```

`cache/` keeps API responses (ETag) and downloaded `.c4z` files; `data/` and `public/` are generated.

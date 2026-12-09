// Add page: builds a prefilled GitHub submission issue (and the matching entry file) from the form.
document.addEventListener("DOMContentLoaded", () => {
  const form = document.getElementById("entry-form");
  if (!form) return;
  const issues = form.dataset.issues;
  const $ = (n) => form.elements[n];
  const btn = document.getElementById("open-pr");
  const issueLink = document.getElementById("open-issue");
  const newFile = `https://github.com/${form.dataset.repo}/new/main`;
  const hints = [...form.querySelectorAll(".form-hint")];
  const dlEntry = document.getElementById("dl-entry");
  const openUpload = document.getElementById("open-upload");
  const uploadPage = `https://github.com/${form.dataset.repo}/upload/main/registry`;
  const found = document.getElementById("found");
  const yamlOut = document.getElementById("yaml-out");
  const yamlPath = document.getElementById("yaml-path");
  const defaultHints = hints.map((h) => h.innerHTML);
  let release = null; // { tag, url, files: [names] } for the GitHub repo typed in

  const mode = () => form.querySelector("input[name=mode]:checked").value;
  const val = (n) => ($(n)?.value || "").trim();
  const isUrl = (s) => /^https:\/\/\S+$/.test(s);
  const slug = (s) => s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 60);
  const q = (s) => (/^[\w./:@-]+$/.test(s) && !/^(true|false|null|yes|no)$/i.test(s) ? s : JSON.stringify(s));
  const cats = () => [...form.querySelectorAll("input[name=cat]:checked")];
  const repoName = () => {
    const m = val("repo").replace(/^https?:\/\/github\.com\//, "").replace(/\.git$/, "").replace(/\/+$/, "")
      .match(/^([A-Za-z0-9][A-Za-z0-9-]{0,38})\/([A-Za-z0-9._-]{1,100})$/);
    return m ? `${m[1]}/${m[2]}` : null;
  };
  const links = () => val("links").split(/\s+/).filter(Boolean);
  const chosen = () => [...found.querySelectorAll("input:checked")].map((i) => i.value);

  function update() {
    const m = mode();
    form.dataset.current = m;
    form.querySelectorAll(".mode").forEach((el) => (el.hidden = !el.dataset.mode.split(" ").includes(m)));
    const missing = [];
    const p = new URLSearchParams();
    let yaml = [], path = "";
    const catLabels = cats().map((c) => c.value), catSlugs = cats().map((c) => c.dataset.slug);
    const logo = val("logo");
    if (logo && !isUrl(logo)) missing.push("a logo link that starts with https://");

    if (m === "github") {
      const repo = repoName();
      if (!repo) missing.push("the repository as owner/repo");
      const files = release ? release.files : [];
      const pick = chosen();
      if (release && !pick.length) missing.push("at least one .c4z file");
      const assets = release && pick.length < files.length ? pick : [];
      p.set("template", "add-driver.yml");
      p.set("title", `Add driver: ${repo || ""}`);
      if (repo) p.set("repository", repo);
      if (assets.length) p.set("c4z_files", assets.join(", "));
      path = `registry/${repo || "owner/repo"}.yml`;
      yaml.push(`repo: ${repo || "owner/repo"}`);
      yaml.push(`categories: [${(catSlugs.length ? catSlugs : ["utility"]).join(", ")}]`);
      if (logo) yaml.push(`logo: ${q(logo)}`);
      if (assets.length) yaml.push("drivers:", ...assets.map((a) => `  - asset: ${q(a)}`));
    } else if (m === "upload") {
      const name = val("name"), author = val("author"), home = val("homepage");
      if (!name) missing.push("the project name");
      if (!author) missing.push("the author");
      for (const k of ["homepage", "source"]) if (val(k) && !isUrl(val(k))) missing.push(`a ${k === "homepage" ? "project page" : k} link that starts with https://`);
      path = `registry/${slug(author) || "author"}/${slug(name) || "name"}/entry.yml`;
      for (const k of ["name", "author", "homepage", "source", "license"]) if (val(k)) yaml.push(`${k}: ${q(val(k))}`);
      yaml.push(`categories: [${(catSlugs.length ? catSlugs : ["utility"]).join(", ")}]`);
      if (logo) yaml.push(`logo: ${q(logo)}`);
      openUpload.href = `${uploadPage}/${slug(author) || "author"}/${slug(name) || "name"}`;
    } else {
      const name = val("name"), author = val("author"), home = val("homepage"), ls = links();
      if (!name) missing.push("the project name");
      if (!author) missing.push("the author");
      if (!isUrl(home)) missing.push("a project page link");
      if (!ls.length) missing.push("at least one download link");
      else if (!ls.every((l) => isUrl(l) && /\.c4z([?#].*)?$/i.test(l))) missing.push("download links that start with https:// and end in .c4z");
      for (const k of ["source", "readme"]) if (val(k) && !isUrl(val(k))) missing.push(`a ${k} link that starts with https://`);
      p.set("template", "add-web-driver.yml");
      p.set("title", `Add driver: ${name}`);
      const ids = { name: "project_name", author: "project_author", homepage: "project_page", source: "source_url", readme: "readme_url", license: "license_name" };
      for (const [k, id] of Object.entries(ids)) if (val(k)) p.set(id, val(k));
      if (ls.length) p.set("download_links", ls.join("\n"));
      path = `registry/${slug(author) || "author"}/${slug(name) || "name"}.yml`;
      for (const k of ["name", "author", "homepage", "source", "readme", "license"]) if (val(k)) yaml.push(`${k}: ${q(val(k))}`);
      yaml.push(`categories: [${(catSlugs.length ? catSlugs : ["utility"]).join(", ")}]`);
      if (logo) yaml.push(`logo: ${q(logo)}`);
      yaml.push("drivers:", ...(ls.length ? ls : ["https://"]).map((l) => `  - url: ${q(l)}`));
    }
    if (!catLabels.length) missing.push("a category");
    else p.set("driver_categories", catLabels.join(", "));
    if (logo) p.set("logo_url", logo);

    const ready = !missing.length;
    const text = yaml.join("\n") + "\n";
    btn.href = `${newFile}?filename=${encodeURIComponent(path)}&value=${encodeURIComponent(text)}`;
    issueLink.href = `${issues}?${p}`;
    for (const b of [issueLink, dlEntry, openUpload]) {
      b.setAttribute("aria-disabled", String(!ready));
      b.classList.toggle("disabled", !ready);
    }
    dlEntry.href = `data:text/yaml;charset=utf-8,${encodeURIComponent(text)}`;
    hints.forEach((h, i) => (ready ? (h.innerHTML = defaultHints[i]) : (h.textContent = `Still needed: ${missing.join(", ")}.`)));
    yamlPath.textContent = path;
    yamlOut.textContent = text;
  }

  // look up the newest release with .c4z files so the author can pick which ones to list
  let timer, asked = "";
  async function lookup() {
    const repo = repoName();
    if (repo === asked) return;
    asked = repo;
    release = null;
    found.innerHTML = "";
    if (!repo) return update();
    found.textContent = "Looking for releases…";
    try {
      const r = await fetch(`https://api.github.com/repos/${repo}/releases?per_page=20`, { headers: { Accept: "application/vnd.github+json" } });
      if (asked !== repo) return;
      if (r.status === 404) { found.textContent = "That repository doesn't exist or isn't public."; return update(); }
      if (!r.ok) { found.textContent = "Couldn't reach GitHub just now. The check on the issue still runs."; return update(); }
      const rel = (await r.json()).find((x) => !x.draft && x.assets.some((a) => /\.c4z$/i.test(a.name)));
      if (!rel) { found.textContent = "No release has a .c4z file attached yet. Publish a release with the driver file first."; return update(); }
      release = { tag: rel.tag_name, url: rel.html_url, files: rel.assets.filter((a) => /\.c4z$/i.test(a.name)).map((a) => a.name) };
      found.textContent = "";
      const head = document.createElement("p");
      head.innerHTML = `Found in <a></a>. Untick any you don't want listed:`;
      Object.assign(head.querySelector("a"), { href: release.url, textContent: release.tag });
      const ul = document.createElement("ul");
      for (const f of release.files) {
        const li = document.createElement("li"), lab = document.createElement("label"), box = document.createElement("input");
        Object.assign(box, { type: "checkbox", value: f, checked: true });
        const code = document.createElement("code");
        code.textContent = f;
        lab.append(box, " ", code);
        li.append(lab);
        ul.append(li);
      }
      found.append(head, ul);
    } catch {
      if (asked === repo) found.textContent = "Couldn't reach GitHub just now. The check on the issue still runs.";
    }
    update();
  }

  form.addEventListener("input", (e) => {
    if (e.target.name === "repo") { clearTimeout(timer); timer = setTimeout(lookup, 450); }
    update();
  });
  form.addEventListener("change", update);
  form.addEventListener("submit", (e) => e.preventDefault());
  for (const b of [issueLink, dlEntry, openUpload])
    b.addEventListener("click", (e) => { if (b.getAttribute("aria-disabled") === "true") e.preventDefault(); });
  update();
});

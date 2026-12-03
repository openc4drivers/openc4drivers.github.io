document.documentElement.classList.add("js");

document.addEventListener("DOMContentLoaded", () => {
  // driver search + category filter, kept in the URL so a search is linkable
  const finder = document.querySelector("[data-finder]");
  if (finder) {
    const q = finder.querySelector("#q");
    const chips = [...finder.querySelectorAll(".chip[data-cat]")];
    const tops = [...finder.querySelectorAll("ul.top > li.row")];
    const count = finder.querySelector("[data-count]");
    const empty = finder.querySelector(".empty");
    const params = new URLSearchParams(location.search);
    q.value = params.get("q") || "";
    const active = new Set((params.get("cat") || "").split(",").filter(Boolean));
    chips.forEach(c => c.setAttribute("aria-pressed", active.has(c.dataset.cat)));

    const apply = () => {
      const terms = q.value.toLowerCase().split(/\s+/).filter(Boolean);
      const filtering = terms.length > 0 || active.size > 0;
      const matches = r => terms.every(t => r.dataset.search.includes(t)) &&
        (!active.size || r.dataset.cats.split(" ").some(c => active.has(c)));
      let shown = 0;
      for (const top of tops) {
        const self = matches(top);
        const parts = [...top.querySelectorAll(".part[data-search]")];
        const more = top.querySelector(".part.more");
        const hits = parts.filter(matches);
        const visible = self || hits.length > 0;
        top.hidden = !visible;
        if (!visible) continue;
        // add-on drivers stay a short line; a search narrows it to the ones that match
        const narrow = filtering && !self;
        for (const part of parts) {
          part.hidden = narrow ? !hits.includes(part) : part.classList.contains("extra");
          part.classList.toggle("hit", filtering && hits.includes(part));
        }
        if (more) more.hidden = narrow;
        const n = el => Number(el.dataset.n || 1);
        shown += (self ? 1 : 0) + (filtering ? hits : parts).reduce((a, el) => a + n(el), 0);
      }
      count.textContent = shown;
      empty.hidden = shown > 0;
      const p = new URLSearchParams();
      if (q.value) p.set("q", q.value);
      if (active.size) p.set("cat", [...active].join(","));
      if (sortSel && sortSel.value !== "stars") p.set("sort", sortSel.value);
      const qs = p.toString();
      history.replaceState(null, "", qs ? "?" + qs : location.pathname);
    };
    // sorting reorders the top-level rows; groups move with their parent
    const sortSel = finder.querySelector("[data-sort]");
    const list = finder.querySelector("ul.top");
    const sorters = {
      name: (a, b) => a.dataset.name.localeCompare(b.dataset.name),
      stars: (a, b) => (Number(b.dataset.stars) - Number(a.dataset.stars)) || sorters.name(a, b),
      updated: (a, b) => b.dataset.updated.localeCompare(a.dataset.updated) || sorters.name(a, b),
    };
    const sortRows = () => {
      const key = sorters[sortSel.value] ? sortSel.value : "stars";
      [...tops].sort(sorters[key]).forEach(r => list.appendChild(r));
    };
    sortSel.value = params.get("sort") || "stars";
    sortSel.addEventListener("change", () => { sortRows(); apply(); });
    sortRows();

    q.addEventListener("input", apply);
    chips.forEach(c => c.addEventListener("click", () => {
      const k = c.dataset.cat;
      active.has(k) ? active.delete(k) : active.add(k);
      c.setAttribute("aria-pressed", active.has(k));
      apply();
    }));
    document.addEventListener("keydown", e => {
      if (e.key === "/" && document.activeElement !== q) { e.preventDefault(); q.focus(); }
    });
    apply();
  }

  // driver page tabs, addressed by #hash
  const tabs = [...document.querySelectorAll(".tabs [data-tab]")];
  if (tabs.length) {
    const names = tabs.map(t => t.dataset.tab);
    const fallback = document.querySelector("#readme .readme") ? "readme" : "docs";
    const show = () => {
      const want = location.hash.slice(1);
      const name = names.includes(want) ? want : fallback;
      tabs.forEach(t => t.setAttribute("aria-selected", t.dataset.tab === name));
      document.querySelectorAll(".tab-panel").forEach(p => p.classList.toggle("active", p.id === name));
      // anchors inside a README (#installation) open the README tab and scroll there
      if (want && !names.includes(want)) {
        const target = document.getElementById(want);
        const panel = target && target.closest(".tab-panel");
        if (target && !panel) target.scrollIntoView();
        if (panel) {
          tabs.forEach(t => t.setAttribute("aria-selected", t.dataset.tab === panel.id));
          document.querySelectorAll(".tab-panel").forEach(p => p.classList.toggle("active", p === panel));
          target.scrollIntoView();
        }
      }
    };
    window.addEventListener("hashchange", show);
    show();
  }

  // a scripted driver doc reports its height from inside its sandbox
  const docApp = document.querySelector("iframe.doc-app");
  if (docApp) window.addEventListener("message", (e) => {
    if (e.source === docApp.contentWindow && e.data && typeof e.data.docHeight === "number")
      docApp.style.height = Math.min(Math.max(e.data.docHeight, 200), 8000) + "px";
  });

  document.querySelectorAll("[data-copy]").forEach(b => b.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(b.dataset.copy); b.textContent = "Copied"; }
    catch { b.textContent = "Select it"; }
    setTimeout(() => (b.textContent = "Copy"), 1600);
  }));
});

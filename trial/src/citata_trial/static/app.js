// Judging buttons, lazy full text, and polling a running answer. No libraries.
// The wording comes from the page (#messages), in the app's language.
const M = JSON.parse(document.getElementById("messages").textContent);
const fill = (s, vals) => s.replace(/\{(\w+)\}/g, (_, k) => vals[k]);
document.addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-judge]");
  if (!b) return;
  const group = b.closest("[data-source]");
  const on = b.getAttribute("aria-pressed") === "true";
  const body = new URLSearchParams({
    question_id: group.dataset.question, kind: group.dataset.kind, source_id: group.dataset.source,
    citation: group.dataset.citation, label: on ? "" : b.dataset.judge,
  });
  const r = await fetch("/judge", { method: "POST", body });
  if (!r.ok) { alert(M.not_saved); return; }
  group.querySelectorAll("button[data-judge]").forEach((x) => x.setAttribute("aria-pressed", "false"));
  if (!on) b.setAttribute("aria-pressed", "true");
});

document.addEventListener("toggle", async (e) => {
  const d = e.target;
  if (!(d instanceof HTMLDetailsElement) || !d.open || !d.dataset.ref || d.dataset.loaded) return;
  const box = d.querySelector(".full");
  let r;
  try { r = await fetch("/provision?" + new URLSearchParams({ ref: d.dataset.ref })); } catch { r = null; }
  if (r && r.status === 401) { location.reload(); return; }
  if (!r || (!r.ok && r.status !== 404)) { box.textContent = M.not_opened; return; }
  box.innerHTML = await r.text();
  d.dataset.loaded = "1";
}, true);

const poll = document.querySelector("[data-poll]");
if (poll) {
  const list = poll.querySelector(".steps");
  let wait = 1500;
  const tick = async () => {
    let r;
    try { r = await fetch("/a/" + poll.dataset.poll + "/status"); } catch { r = null; }
    if (r && r.status === 401) { location.reload(); return; }
    if (!r || !r.ok) { wait = Math.min(wait * 2, 15000); setTimeout(tick, wait); return; }
    wait = 1500;
    const a = await r.json();
    list.replaceChildren(...a.steps.map((s) => {
      const li = document.createElement("li");
      const n = (s.hits || []).length;
      li.textContent = s.tool === "kb_search" ? fill(M.step_search, { q: s.query, n })
        : s.tool === "kb_expand" ? fill(s.error ? M.step_expand_failed : M.step_expand, { r: (s.seeds || []).join(M.sep), n })
        : fill(M.step_read, { r: s.ref || s.tool }) + (s.error ? M.step_none : "");
      return li;
    }));
    if (a.status === "running") setTimeout(tick, wait);
    else location.reload();
  };
  setTimeout(tick, 1000);
}

// 收录: filter the list as the tester types; a corpus with nothing left is hidden.
const filter = document.querySelector("[data-filter]");
if (filter) {
  filter.addEventListener("input", () => {
    const words = filter.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    for (const li of document.querySelectorAll(filter.dataset.filter)) {
      const text = li.dataset.text.toLowerCase();
      li.hidden = !words.every((w) => text.includes(w));
    }
    let shown = 0;
    for (const d of document.querySelectorAll("#contents details")) {
      const n = d.querySelectorAll("li:not([hidden])").length;
      d.hidden = n === 0;
      d.querySelector("[data-count]").textContent = fill(M.count, { n });
      shown += n;
    }
    document.getElementById("shown").textContent = shown;
  });
}

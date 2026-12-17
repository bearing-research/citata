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

// An answer's time, model calls, tokens and cost on one line, as the page renders it (web.meter).
const meter = (elapsed, u) => {
  const parts = [fill(M.meter_time, { s: Math.round(elapsed) })];
  if (u) {
    parts.push(fill(M.meter_calls, { n: u.requests || 0 }));
    parts.push(fill(M.meter_tokens, { i: (u.input_tokens || 0).toLocaleString("en-US"), o: (u.output_tokens || 0).toLocaleString("en-US") }));
    if (u.cost != null) parts.push(fill(M.meter_cost, { c: Number(u.cost).toFixed(4) }));
  }
  return parts.join(M.meter_sep);
};

const poll = document.querySelector("[data-poll]");
if (poll) {
  const list = poll.querySelector(".steps");
  const line = poll.querySelector(".meter");
  // the clock runs here between polls, from the server's elapsed time, so a wrong clock on the phone does not matter
  // (stopped while the answer waits for its turn: its time counts from its turn)
  let base = Number(line.dataset.elapsed) || 0, since = Date.now(), usage = null, waiting = "queued" in line.dataset;
  const show = () => { line.textContent = meter(waiting ? 0 : base + (Date.now() - since) / 1000, usage); };
  const clock = setInterval(show, 1000);
  let wait = 1500;
  const tick = async () => {
    let r;
    try { r = await fetch("/a/" + poll.dataset.poll + "/status"); } catch { r = null; }
    if (r && r.status === 401) { location.reload(); return; }
    if (!r || !r.ok) { wait = Math.min(wait * 2, 15000); setTimeout(tick, wait); return; }
    wait = 1500;
    const a = await r.json();
    base = a.elapsed; since = Date.now(); usage = a.usage; waiting = a.queued; show();
    poll.querySelector(".state").textContent = a.queued ? M.queued : M.running;
    // answers stored before 17 December 2026 name the tools kb_search and kb_expand
    list.replaceChildren(...a.steps.map((s) => {
      const li = document.createElement("li");
      const n = (s.hits || []).length;
      li.textContent = ["search_provisions", "kb_search"].includes(s.tool) ? fill(M.step_search, { q: s.query, n })
        : ["expand_question", "kb_expand"].includes(s.tool) ? fill(s.error ? M.step_expand_failed : M.step_expand, { r: (s.seeds || []).join(M.sep), n })
        : fill(M.step_read, { r: s.ref || s.tool }) + (s.error ? M.step_none : "");
      return li;
    }));
    if (a.status === "running") setTimeout(tick, wait);
    else { clearInterval(clock); location.reload(); }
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

// The home page: the links to the other mode and to the examples carry the day chosen, none when it is today.
const day = document.querySelector("#on[data-today]");
if (day) {
  const carry = () => {
    for (const a of document.querySelectorAll(".tabs a, a.starter")) {
      const u = new URL(a.href);
      if (day.value && day.validity.valid && day.value !== day.dataset.today) u.searchParams.set("on", day.value);
      else u.searchParams.delete("on");
      a.href = u;
    }
  };
  day.addEventListener("change", carry);
  window.addEventListener("pageshow", carry); // also a page the browser restored, with the day as it was left
}

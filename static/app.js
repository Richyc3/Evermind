"use strict";
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

async function api(path, options = {}) {
  const res = await fetch(path, {headers: {"Content-Type": "application/json"},
                                 ...options});
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
  return data;
}

const EXAMPLES = [
  "What did I decide about the launch price?",
  "Who do I know who does video editing?",
  "What was the idea about the garden streak?",
  "When is my dentist appointment?",
];

function metaLine(m) {
  const bits = [`<span class="kind">${esc(m.kind)}</span>`,
                esc((m.created_at || "").slice(0, 10))];
  if (m.due_at) bits.push(`due ${esc(m.due_at)}`);
  if (m.status === "done") bits.push("done");
  for (const t of m.tags || []) bits.push(`<span class="tag">#${esc(t)}</span>`);
  return `<div class="meta">${bits.join("")}</div>`;
}

/* ---------- capture ---------- */
async function capture() {
  const text = $("capture-text").value.trim();
  if (!text) { $("capture-hint").textContent = "Write something first — messy is fine."; return; }
  try {
    const {memory, warning} = await api("/api/memories", {method: "POST", body: JSON.stringify({
      text, kind: $("capture-kind").value || null,
      due_at: $("capture-due").value || null})});
    $("capture-text").value = ""; $("capture-due").value = "";
    $("capture-hint").textContent =
      `Remembered as a ${memory.kind}` +
      (memory.tags.length ? ` · tagged ${memory.tags.map(t => "#" + t).join(" ")}` : "") +
      (memory.due_at ? ` · due ${memory.due_at}` : "") +
      ". Planner and Follow-up can see it now." +
      (warning ? ` ⚠ ${warning}` : "");
    refreshAll();
  } catch (e) { $("capture-hint").textContent = e.message; }
}

/* ---------- ask ---------- */
async function ask(question) {
  const q = (question || $("ask-input").value).trim();
  if (!q) return;
  $("ask-input").value = q;
  const box = $("answer"); box.hidden = false; box.textContent = "Thinking from your memories…";
  try {
    const r = await api("/api/ask", {method: "POST",
      body: JSON.stringify({question: q})});
    const m = r.metrics;
    box.innerHTML = `${esc(r.answer)}<div class="meta" style="margin-top:.6rem">
      <span>${m.memories_retrieved} of ${m.memories_total} memories retrieved</span>
      <span>${m.retrieval_tokens} tokens vs ${m.baseline_tokens} baseline</span>
      <span class="saved">${m.percent_saved}% fewer tokens</span>
      <span>retrieval ${m.retrieval_ms} ms</span></div>`;
    $("sources").innerHTML = r.sources.map((s, i) => `
      <div class="source">${metaLine(s)}
        <div><b>[${i + 1}]</b> ${esc(s.text)}</div>
        <div class="meta"><span>relevance ${s.score}</span>
        <span>matched: ${esc(s.matched_terms.join(", "))}</span></div>
      </div>`).join("");
    loadActivity();
  } catch (e) { box.textContent = e.message; }
}

/* ---------- dashboard ---------- */
async function loadDashboard() {
  const d = await api("/api/dashboard");
  $("dashboard-method").textContent = d.method;
  const t = d.totals;
  $("dashboard-totals").innerHTML = `
    <div class="total"><b>${t.baseline_tokens.toLocaleString()}</b><span>baseline tokens (${t.questions} questions)</span></div>
    <div class="total"><b>${t.retrieval_tokens.toLocaleString()}</b><span>Evermind retrieval tokens</span></div>
    <div class="total"><b class="saved">${t.percent_saved}%</b><span>fewer tokens, same grounded answers</span></div>`;
  $("dashboard-rows").innerHTML = d.rows.map(r => `
    <div class="dash-row">
      <div class="dash-q">${esc(r.question)}
        <span class="saved">−${r.percent_saved}%</span></div>
      <div class="bar"><span class="n">Baseline (all ${r.memories_total})</span>
        <div class="track"><div class="fill base" style="width:100%"></div></div>
        <span>${r.baseline_tokens} tok</span></div>
      <div class="bar"><span class="n">Evermind (${r.memories_retrieved} retrieved)</span>
        <div class="track"><div class="fill retr"
          style="width:${r.baseline_tokens ? Math.max(2, 100 * r.retrieval_tokens / r.baseline_tokens) : 0}%"></div></div>
        <span>${r.retrieval_tokens} tok · ${r.retrieval_ms} ms</span></div>
    </div>`).join("");
}

/* ---------- today ---------- */
function todayList(id, items, render) {
  $(id).innerHTML = items.length
    ? items.map(render).join("")
    : `<li class="empty">Nothing here — all clear.</li>`;
}
async function loadToday() {
  const t = await api("/api/today");
  todayList("today-tasks", t.due_tasks, m => `<li>
    ${m.overdue ? `<span class="overdue">Overdue · </span>` :
      m.due_in_days === 0 ? `<b>Today · </b>` : `In ${m.due_in_days}d · `}
    ${esc(m.text)}</li>`);
  todayList("today-decisions", t.open_decisions,
    m => `<li>${esc(m.text)}</li>`);
  todayList("today-followups", t.follow_ups,
    m => `<li>${esc(m.text)}</li>`);
}

/* ---------- timeline ---------- */
async function loadTimeline() {
  const q = encodeURIComponent($("search").value.trim());
  const kind = encodeURIComponent($("kind-filter").value);
  const {memories} = await api(`/api/memories?q=${q}&kind=${kind}`);
  $("timeline").innerHTML = memories.length ? memories.map(m => `
    <div class="memory ${m.status === "done" ? "done" : ""}" data-id="${m.id}">
      ${metaLine(m)}
      <div class="text">${esc(m.text)}</div>
      <div class="actions">
        <button data-act="edit">Edit</button>
        <button data-act="toggle">${m.status === "done" ? "Reopen" : "Mark done"}</button>
        <button data-act="forget">Forget this</button>
      </div>
    </div>`).join("")
    : `<p class="empty">No memories match. Capture one above.</p>`;
}

$("timeline").addEventListener("click", async (ev) => {
  const btn = ev.target.closest("button[data-act]");
  if (!btn) return;
  const card = btn.closest(".memory");
  const id = card.dataset.id;
  const act = btn.dataset.act;
  try {
    if (act === "forget") {
      if (!confirm("Forget this memory for every agent? This can't be undone.")) return;
      const r = await api(`/api/memories/${id}`, {method: "DELETE"});
      if (r.warning) alert(r.warning);
    } else if (act === "toggle") {
      const done = card.classList.contains("done");
      const r = await api(`/api/memories/${id}`, {method: "PATCH",
        body: JSON.stringify({status: done ? "open" : "done"})});
      if (r.warning) alert(r.warning);
    } else if (act === "edit") {
      const textEl = card.querySelector(".text");
      const current = textEl.textContent;
      textEl.innerHTML = `<textarea rows="3">${esc(current)}</textarea>
        <div class="actions"><button data-save>Save</button>
        <button data-cancel>Cancel</button></div>`;
      textEl.querySelector("[data-cancel]").onclick = loadTimeline;
      textEl.querySelector("[data-save]").onclick = async () => {
        const text = textEl.querySelector("textarea").value.trim();
        if (!text) return;
        const r = await api(`/api/memories/${id}`, {method: "PATCH",
          body: JSON.stringify({text})});
        if (r.warning) alert(r.warning);
        refreshAll();
      };
      return;
    }
    refreshAll();
  } catch (e) { alert(e.message); }
});

/* ---------- activity ---------- */
async function loadActivity() {
  const {activity} = await api("/api/activity");
  $("activity").innerHTML = activity.length
    ? activity.map(a => `<li><b>${esc(a.agent)}</b> — ${esc(a.event)}</li>`).join("")
    : `<li class="empty">Capture or ask something — handoffs between agents show up here.</li>`;
}

async function refreshAll() {
  await Promise.all([loadTimeline(), loadToday(), loadDashboard(), loadActivity()]);
}

$("capture-btn").onclick = capture;
$("capture-text").addEventListener("keydown", e => {
  if ((e.metaKey || e.ctrlKey) && e.key === "Enter") capture();
});
$("ask-btn").onclick = () => ask();
$("ask-input").addEventListener("keydown", e => { if (e.key === "Enter") ask(); });
$("ask-chips").innerHTML = EXAMPLES.map(q =>
  `<button class="chip">${esc(q)}</button>`).join("");
$("ask-chips").addEventListener("click", e => {
  if (e.target.classList.contains("chip")) ask(e.target.textContent);
});
let searchTimer;
$("search").addEventListener("input", () => {
  clearTimeout(searchTimer); searchTimer = setTimeout(loadTimeline, 200);
});
$("kind-filter").onchange = loadTimeline;
$("reset-btn").onclick = async () => {
  if (!confirm("Restore the demo seed week? Your captured memories here will be replaced.")) return;
  await api("/api/reset", {method: "POST", body: "{}"});
  $("answer").hidden = true; $("sources").innerHTML = "";
  refreshAll();
};

api("/api/health").then(h => {
  $("layer-badge").textContent =
    `${h.layer} memory · ${h.memories} memories · free`;
}).catch(() => {});
refreshAll();

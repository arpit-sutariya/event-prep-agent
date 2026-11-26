// Chat-first UI. The chat drives the same API as before: a message starts a plan, follow-up messages
// answer the agent's questions, and "yes"/"no" (or the card buttons) approve or reject a proposal.
// The chat transcript lives in localStorage; plans, calendar and outbox always come from the server.
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const FIELD_NAMES = { title: "Event", event_start: "Starts", event_end: "Ends", attendees: "Attendees", prep_minutes: "Prep",
  prep_deadline: "Prep done by", rehearsal: "Rehearsal", rehearsal_minutes: "Rehearsal length", rehearsal_day: "Rehearsal day",
  rehearsal_with: "Rehearsal with", reminder_email: "Reminder email", reminder_lead_hours: "Send reminder", reminder_to: "Reminder to",
  agenda: "Agenda", slides_reminder: "Remind me to finish" };
const ORDER = Object.keys(FIELD_NAMES);
const ICONS = { prep: "📝", rehearsal: "🎤", email: "✉️", reminder: "⏰" };
const STATUS_LABEL = { needs_info: "Needs info", awaiting_approval: "Needs approval", active: "Active", done: "Done", rejected: "Rejected" };
const YES = /^(y|yes|yep|yeah|approve|approved|book|book it|go|go ahead|do it|ok|okay|sure|confirm|looks good|lgtm|sounds good)\b/i;
const NO = /^(n|no|nope|reject|cancel|don'?t|keep|keep (it|the current plan))\b/i;
const KEY = "epa.chat.v1";

let S = null, bootId = null, people = {}, OB = null, busy = false;
let T = JSON.parse(localStorage.getItem(KEY) || "null") || { msgs: [], ask: null };
let drawer = { open: false, tab: "next", plan: null };

// ------------------------------------------------------------ helpers
async function api(url, body, method) {
  const r = await fetch(url, { method: method || (body ? "POST" : "GET"), headers: { "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail || `Request failed (${r.status})`);
  return j;
}
function toast(msg) {
  const t = document.createElement("div"); t.className = "toast"; t.textContent = msg; document.body.appendChild(t);
  setTimeout(() => t.remove(), 4200);
}
const save = () => localStorage.setItem(KEY, JSON.stringify(T));
const name = (email) => (people[email] ? people[email].name : email);
const names = (list) => (list || []).map(name).join(", ");
const planRow = (id) => (S ? S.plans.find((p) => p.id === id) : null);
function statusTag(st) {
  const cls = st === "awaiting_approval" || st === "needs_info" ? "attn" : st === "active" ? "live" : st === "done" ? "ok" : st === "rejected" ? "bad" : "";
  return `<span class="tag ${cls}">${esc(STATUS_LABEL[st] || (st || "").replaceAll("_", " "))}</span>`;
}
function liveTag(st) {
  const cls = ["confirmed", "sent", "delivered"].includes(st) ? "ok" : ["unknown", "cancelled", "not created"].includes(st) ? "bad" : "";
  return `<span class="tag ${cls}">${esc(st)}</span>`;
}
function srcLabel(src) {
  if (!src) return "";
  if (src.startsWith("calendar:")) return "calendar";
  if (src.startsWith("doc:")) { const [doc, para] = src.slice(4).split("#"); return `${doc} ¶${para.slice(1)}`; }
  if (src === "answer") return "you";
  return src;
}
function showValue(k, v) {
  if (v === true) return "Yes"; if (v === false) return "No";
  if (k.endsWith("_minutes")) return v >= 60 ? `${Math.floor(v / 60)}h${v % 60 ? ` ${v % 60}m` : ""}` : `${v} min`;
  if (k === "reminder_lead_hours") return `${v}h before`;
  if (Array.isArray(v)) return names(v);
  if (typeof v === "string" && /^\d{4}-\d\d-\d\d$/.test(v)) return new Date(v + "T12:00:00").toLocaleDateString("en-US", { weekday: "short", month: "short", day: "numeric" });
  if (typeof v === "string" && /^\d{4}-\d\d-\d\dT/.test(v)) return new Date(v).toLocaleString("en-US", { timeZone: S.tz, weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  return String(v);
}
function factsOf(p) {
  const f = (p.understanding || {}).fields || {};
  return ORDER.filter((k) => f[k] && f[k].value !== null && f[k].value !== undefined && f[k].value !== false && k !== "title")
    .map((k) => ({ k: FIELD_NAMES[k], v: showValue(k, f[k].value), src: srcLabel(f[k].source) }));
}
const titleOf = (p) => (((p.understanding || {}).fields || {}).title || {}).value || "your event";

// ------------------------------------------------------------ chat thread
function push(m) { T.msgs.push(m); save(); render(); }
function say(text, extra) { push({ role: "bot", kind: "text", text, ...extra }); }

function canDecide(m) {
  const row = planRow(m.planId);
  if (!row || row.status !== "awaiting_approval" || row.version !== m.planVersion) return false;
  const last = [...T.msgs].reverse().find((x) => x.kind === "proposal" && x.planId === m.planId);
  return last === m;
}
function itemHtml(a, right, extra) {
  return `<div class="item"><div class="ico">${ICONS[a.kind] || "•"}</div><div><div class="ti">${esc(a.title)}</div><div class="w">${esc(a.when)}${extra || ""}</div>
    ${a.body ? `<details><summary>Preview email</summary><pre>${esc(a.body)}</pre></details>` : ""}</div>${right || "<div></div>"}</div>`;
}
function renderMsg(m, i) {
  if (m.role === "user") return `<div class="msg user"><div class="bubble">${esc(m.text)}</div></div>`;
  let inner = "";
  if (m.kind === "text") inner = `<div class="text">${esc(m.text).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>")}</div>`;
  if (m.kind === "understood") inner = `<div class="text">Here's what I understood about <b>${esc(m.title)}</b>:</div>
    <div class="card"><div class="facts">${m.facts.map((f) => `<span class="fact"><span class="k">${esc(f.k)}</span>${esc(f.v)}${f.src ? `<span class="src">${esc(f.src)}</span>` : ""}</span>`).join("") || `<span class="empty">Not much yet.</span>`}</div></div>`;
  if (m.kind === "proposal") {
    const pr = m.proposal, live = canDecide(m), st = (planRow(m.planId) || {}).status;
    const after = live ? "" : `<span class="done-note">${st === "active" ? "Approved ✓" : st === "rejected" ? "Rejected" : "Superseded"}</span>`;
    inner = `<div class="text">${esc(m.intro)}</div>
      <div class="card ${live ? "hot" : ""}"><div class="card-h"><h4>Proposed plan</h4><span class="sub">Version ${pr.version} · ${pr.items.length} item${pr.items.length === 1 ? "" : "s"}</span></div>
      ${pr.reason ? `<div class="reason">${esc(pr.reason)}</div>` : ""}
      ${pr.diff && pr.diff.length ? `<div class="diff">${pr.diff.map((d) => `<div class="${d.change}">${esc(d.kind)}: ${esc(d.text)}</div>`).join("")}</div>` : ""}
      ${(pr.warnings || []).map((w) => `<div class="warn">⚠ ${esc(w)}</div>`).join("")}
      <div class="items">${pr.items.map((a) => itemHtml(a, "", a.with.length ? ` · with ${esc(names(a.with))}` : "")).join("")}</div>
      <div class="actions"><button class="btn primary" data-decide="approve" data-i="${i}" ${live ? "" : "disabled"}>Approve and book</button>
        <button class="btn" data-decide="reject" data-i="${i}" ${live ? "" : "disabled"}>${m.hasLive ? "Keep current plan" : "Reject"}</button>${after}</div></div>`;
  }
  if (m.kind === "live") inner = `<div class="text">${esc(m.intro)}</div>
    <div class="card"><div class="card-h"><h4>${esc(m.title)}</h4><button class="btn" style="height:28px;padding:0 10px;font-size:12px" data-open-plan="${m.planId}">Details</button></div>
    <div class="items">${m.items.map((a) => itemHtml(a, liveTag(a.status), a.to ? ` · to ${esc(names(a.to))}` : "")).join("")}</div></div>`;
  return `<div class="msg bot ${m.event ? "event" : ""}"><span class="orb av"></span><div class="body">${inner}</div></div>`;
}
function hero() {
  return `<div class="hero"><div class="orb"></div><h1>What are you <span>preparing for?</span></h1></div>`;
}
function render() {
  const th = $("#thread");
  $("#chat").classList.toggle("empty", !T.msgs.length);
  th.innerHTML = T.msgs.length ? T.msgs.map(renderMsg).join("") + (busy ? `<div class="msg bot"><span class="orb av"></span><div class="typing"><i></i><i></i><i></i></div></div>` : "") : hero();
  th.querySelectorAll("[data-decide]").forEach((b) => (b.onclick = () => { const m = T.msgs[+b.dataset.i]; decide(m, b.dataset.decide, b.textContent); }));
  th.querySelectorAll("[data-open-plan]").forEach((b) => (b.onclick = () => openDrawer("plans", b.dataset.openPlan)));
  th.scrollTop = th.scrollHeight;
  renderQuick();
}
function renderQuick() {
  const pending = pendingProposal();
  let html = "";
  if (T.ask) html = `<button data-q="skip">Skip this question</button>`;
  else if (pending) html = `<button data-q="approve">✓ Approve and book</button><button data-q="reject">${pending.hasLive ? "Keep current plan" : "Reject"}</button>`;
  $("#quick").innerHTML = html;
  $("#quick").querySelectorAll("[data-q]").forEach((b) => (b.onclick = () => {
    if (b.dataset.q === "skip") send("skip");
    else decide(pending, b.dataset.q, b.textContent.replace("✓ ", ""));
  }));
  $("#input").placeholder = T.ask ? "Type your answer…" : pending ? "Say “yes” to book it, or describe another event…" : "Tell me what you're preparing for…";
}
function pendingProposal() { return [...T.msgs].reverse().find((m) => m.kind === "proposal" && canDecide(m)); }
function setBusy(b) { busy = b; $("#send").disabled = b; render(); }

// What the agent says about a plan's current state.
function narrate(p, { fresh = false, intro } = {}) {
  if (fresh) push({ role: "bot", kind: "understood", planId: p.id, title: titleOf(p), facts: factsOf(p) });
  if (p.waiting && p.waiting.type === "questions" && p.questions.length) {
    T.ask = { planId: p.id, qs: p.questions, i: 0, answers: {} };
    say(p.questions.length === 1 ? "One thing I couldn't find:" : `I couldn't find ${p.questions.length} things. One at a time:`);
    say(`**${p.questions[0].text}**`);
  } else if (p.proposal && p.waiting && p.waiting.type === "approval") {
    push({ role: "bot", kind: "proposal", planId: p.id, planVersion: p.version, hasLive: p.live.length > 0, proposal: p.proposal,
      intro: intro || (p.proposal.reason ? "Something changed, so I re-planned. Here's the update:" : "Here's what I'd schedule. Approve it and I'll book everything:") });
  } else if (p.status === "active") {
    pushLive(p, "All booked ✓ I'll keep an eye on your calendar and check with you if anything changes.");
  } else if (p.status === "rejected") {
    say("Okay, nothing was booked.");
  } else if (p.status === "done") {
    say(`**${titleOf(p)}** has happened, so that plan is finished.`);
  }
}
function pushLive(p, intro) {
  push({ role: "bot", kind: "live", planId: p.id, title: titleOf(p), intro,
    items: p.live.map((a) => ({ kind: a.kind, title: a.title, when: a.when, to: a.to, status: a.status })) });
}

// ------------------------------------------------------------ sending
async function send(text) {
  text = text.trim();
  if (!text || busy) return;
  push({ role: "user", text });
  if (T.ask) return answer(text);
  const pending = pendingProposal();
  if (pending && YES.test(text)) return decide(pending, "approve", null, true);
  if (pending && NO.test(text)) return decide(pending, "reject", null, true);
  setBusy(true);
  try { const p = await api("/api/plans", { goal: text }); await loadState(); setBusy(false); narrate(p, { fresh: true }); }
  catch (e) { setBusy(false); say(`Sorry, that didn't work: ${e.message}`); }
  refreshSide();
}
async function answer(text) {
  const a = T.ask, q = a.qs[a.i];
  if (!/^skip$/i.test(text)) a.answers[q.field] = text;
  a.i++; save();
  if (a.i < a.qs.length) return say(`**${a.qs[a.i].text}**`);
  T.ask = null; save();
  setBusy(true);
  try { const p = await api(`/api/plans/${a.planId}/answer`, { answers: a.answers }); await loadState(); setBusy(false); say("Thanks, that's what I needed."); narrate(p); }
  catch (e) { setBusy(false); say(`Sorry, that didn't work: ${e.message}`); }
  refreshSide();
}
async function decide(m, action, label, typed) {
  if (!m || busy) return;
  if (!typed) push({ role: "user", text: label || (action === "approve" ? "Approve and book" : "Reject") });
  setBusy(true);
  try {
    const r = await api(`/api/plans/${m.planId}/decide`, { action, version: m.planVersion });
    await loadState(); setBusy(false);
    if (action === "approve" && r.waiting && r.waiting.type === "approval") narrate(r, { intro: "Your calendar changed since I proposed this, so I re-planned. Have another look:" });
    else if (action === "reject") say(m.hasLive ? "Okay, keeping the current plan." : "Okay, nothing was booked.");
    else narrate(r);
  } catch (e) {
    setBusy(false);
    await waitForServer(e);
    try { const p = await api(`/api/plans/${m.planId}`); if (p.status === "active") pushLive(p, "The server restarted mid-booking. I picked up where it stopped. Here's where things stand:"); } catch (_) { /* gone */ }
  }
  refreshSide();
}

// ------------------------------------------------------------ server state + side panel
async function loadState() {
  S = await api("/api/state");
  people = Object.fromEntries(S.people.map((p) => [p.email, p]));
  if (bootId && bootId !== S.boot_id) toast(S.resumed.length ? `Server restarted and resumed ${S.resumed.length} interrupted step(s).` : "Server restarted. Saved plans were reloaded.");
  bootId = S.boot_id;
  $("#now").textContent = S.now_text;
  const attn = S.plans.filter((p) => p.status === "awaiting_approval" || p.status === "needs_info").length;
  $("#attn-count").hidden = !attn; $("#attn-count").textContent = attn;
  const n = S.faults.length;
  $("#fault-count").hidden = !n; $("#fault-count").textContent = n;
  $("#faults").hidden = !n; $("#faults").textContent = n ? `Armed: ${S.faults.join(", ").replaceAll("_", " ")}` : "";
}
async function refreshSide() {
  const o = await api("/api/outbox");
  if (OB) { // announce what happened in the background since last time
    const before = Object.fromEntries(OB.emails.map((e) => [e.action_key, e.status]));
    o.emails.filter((e) => e.status === "sent" && before[e.action_key] !== "sent").forEach((e) => say(`✉️ Sent **${e.subject}** to ${names(e.to)}.`, { event: true }));
    const delivered = new Set(OB.reminders.filter((r) => r.delivered_at).map((r) => r.text + r.due));
    o.reminders.filter((r) => r.delivered_at && !delivered.has(r.text + r.due)).forEach((r) => say(`⏰ Reminder: **${r.text}**`, { event: true }));
  }
  OB = o;
  if (drawer.open) renderDrawer();
  render();
}
async function renderDrawer() {
  document.querySelectorAll("[data-dtab]").forEach((b) => b.classList.toggle("on", b.dataset.dtab === drawer.tab));
  const body = $("#dbody");
  if (drawer.tab === "calendar") body.innerHTML = await calendarHtml();
  if (drawer.tab === "next") { body.innerHTML = await upNextHtml(); body.querySelectorAll("[data-goto]").forEach((b) => (b.onclick = () => gotoPlan(b.dataset.goto))); }
  if (drawer.tab === "inbox") {
    body.innerHTML = `<div class="sec-h">Sources the agent can read</div>` + S.documents.map((d) => `<div class="row click" data-doc="${d.id}"><div><div class="t">${esc(d.title)}</div><div class="s">from ${esc(d.sender)}</div></div><span class="s">Open ›</span></div>`).join("");
    body.querySelectorAll("[data-doc]").forEach((el) => (el.onclick = () => {
      const d = S.documents.find((x) => x.id === el.dataset.doc);
      modal(`<h3>${esc(d.title)}</h3><div class="s" style="color:var(--ink3)">from ${esc(d.sender)}</div><pre>${esc(d.body)}</pre>`);
    }));
  }
  if (drawer.tab === "plans") {
    if (drawer.plan) { body.innerHTML = await planDetailHtml(drawer.plan); body.querySelector(".back").onclick = () => { drawer.plan = null; renderDrawer(); }; }
    else {
      body.innerHTML = `<div class="sec-h">All plans</div>` + (S.plans.map((p) => `<div class="row click" data-plan="${p.id}"><div><div class="t">${esc(p.title || p.goal.slice(0, 50))}</div><div class="s">Version ${p.version}</div></div>${statusTag(p.status)}</div>`).join("") || `<div class="empty">No plans yet. Start one in the chat.</div>`);
      body.querySelectorAll("[data-plan]").forEach((el) => (el.onclick = () => { drawer.plan = el.dataset.plan; renderDrawer(); }));
    }
  }
}
async function calendarHtml() {
  const c = await api("/api/calendar");
  const H0 = 8, H1 = 18, px = 460 / (H1 - H0);
  let html = `<div class="cal"><div></div>${c.days.map((d) => `<div class="hd ${d.date === c.now.date ? "today" : ""}"><span>${d.label}</span></div>`).join("")}`;
  html += `<div class="hours">${Array.from({ length: H1 - H0 + 1 }, (_, i) => `<span style="top:${i * px}px">${((H0 + i - 1) % 12) + 1}</span>`).join("")}</div>`;
  c.days.forEach((d) => {
    const evs = c.events.filter((e) => e.date === d.date && e.end > H0 && e.start < H1);
    html += `<div class="col">${evs.map((e) => {
      const top = (Math.max(e.start, H0) - H0) * px, h = Math.max(13, (Math.min(e.end, H1) - Math.max(e.start, H0)) * px - 1);
      const cls = e.status === "cancelled" ? "cancelled" : e.source === "agent" ? "agent" : e.id === "seed_main" ? "main" : "";
      return `<div class="ev ${cls}" style="top:${top}px;height:${h}px" title="${esc(e.label)} ${esc(e.title)}">${esc(e.title)}</div>`;
    }).join("")}${c.now.date === d.date && c.now.hour >= H0 && c.now.hour <= H1 ? `<div class="nowline" style="top:${(c.now.hour - H0) * px}px"></div>` : ""}</div>`;
  });
  return html + `</div><div class="legend"><span><i class="k-agent"></i>Booked by agent</span><span><i class="k-main"></i>Main event</span><span><i class="k-ext"></i>Other</span></div>`;
}
async function upNextHtml() {
  // What needs the user, then everything still ahead on the calendar, in the outbox and in reminders.
  const todo = S.plans.filter((p) => p.status === "awaiting_approval" || p.status === "needs_info").map((p) =>
    `<div class="todo"><div><div class="t">${esc(p.title || p.goal.slice(0, 50))}</div><div class="s">${p.status === "needs_info" ? "I have a question for you" : "Plan ready for your approval"}</div></div>
      <button class="btn primary" data-goto="${p.id}">${p.status === "needs_info" ? "Answer" : "Review"}</button></div>`).join("");
  const c = await api("/api/calendar"), o = OB || { emails: [], reminders: [] };
  const h12 = (h) => { const m = Math.round((h % 1) * 60); return `${((Math.floor(h) + 11) % 12) + 1}${m ? ":" + String(m).padStart(2, "0") : ""} ${h < 12 ? "AM" : "PM"}`; };
  const later = (e) => e.date > c.now.date || (e.date === c.now.date && e.end > c.now.hour);
  const dayLabel = Object.fromEntries(c.days.map((d) => [d.date, d.label]));
  const events = c.events.filter((e) => e.source === "agent" && e.status !== "cancelled" && later(e))
    .sort((a, b) => a.date.localeCompare(b.date) || a.start - b.start)
    .map((e) => `<div class="row"><div><div class="t">${e.title.toLowerCase().startsWith("rehearsal") ? "🎤" : "📝"} ${esc(e.title)}</div><div class="s">${esc(dayLabel[e.date] || e.date)} · ${h12(e.start)} to ${h12(e.end)}</div></div><span class="tag live">booked</span></div>`).join("");
  const mails = o.emails.filter((m) => m.status !== "sent").map((m) => `<div class="row"><div><div class="t">✉️ ${esc(m.subject)}</div><div class="s">${esc(m.due)} · to ${esc(names(m.to))}</div></div><span class="tag ${m.status === "unknown" ? "bad" : ""}">${esc(m.status)}</span></div>`);
  const rems = o.reminders.filter((r) => !r.delivered_at).map((r) => `<div class="row"><div><div class="t">⏰ ${esc(r.text)}</div><div class="s">${esc(r.due)}</div></div><span class="tag">pending</span></div>`);
  const sent = o.emails.filter((m) => m.status === "sent").length + o.reminders.filter((r) => r.delivered_at).length;
  return `${todo ? `<div class="block"><div class="sec-h">Needs you</div>${todo}</div>` : ""}
    <div class="block"><div class="sec-h">On your calendar</div>${events ? `<div class="tl">${events}</div>` : `<div class="empty">Nothing booked yet. Tell me about an event in the chat.</div>`}</div>
    <div class="block"><div class="sec-h">Emails &amp; reminders</div>${mails.length + rems.length ? `<div class="tl">${[...mails, ...rems].join("")}</div>` : `<div class="empty">Nothing waiting to go out.</div>`}
    ${sent ? `<div class="s" style="color:var(--ink3);font-size:12px;margin-top:8px">${sent} already sent or delivered</div>` : ""}</div>`;
}
function gotoPlan(id) {
  closeDrawer();
  const i = T.msgs.map((m) => m.planId).lastIndexOf(id);
  const el = $("#thread").children[i];
  if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
  setTimeout(() => $("#input").focus(), 300);
}
async function planDetailHtml(id) {
  let p; try { p = await api(`/api/plans/${id}`); } catch (e) { return `<button class="back">‹ All plans</button><div class="empty">This plan no longer exists.</div>`; }
  const u = p.understanding || { fields: {}, citations: [] };
  const facts = ORDER.filter((k) => u.fields[k] && u.fields[k].value !== null && u.fields[k].value !== undefined).map((k) => {
    const f = u.fields[k], l = srcLabel(f.source);
    return `<dt>${FIELD_NAMES[k]}</dt><dd>${esc(showValue(k, f.value)).replaceAll("\n", "<br>")}${l ? `<span class="src">${esc(l)}</span>` : ""}</dd>`;
  }).join("");
  const cites = (u.citations || []).map((c) => `<div class="quote"><div class="qt">${esc(c.title)} · ¶${c.id.split("#p")[1]}</div>${esc(c.text)}</div>`).join("");
  const summary = (a) => { const d = a.detail || {}; return d.title || d.goal || (d.details ? d.details.join("; ") : "") || d.text || d.key || (d.version ? `version ${d.version}` : "") || ""; };
  return `<button class="back">‹ All plans</button>
    <div class="card-h"><h3 style="margin:0;font-family:var(--display)">${esc(titleOf(p))}</h3>${statusTag(p.status)}</div>
    ${p.live.length ? `<div class="block"><div class="sec-h">Live plan</div><div class="items">${p.live.map((a) => itemHtml(a, liveTag(a.status), a.to ? ` · to ${esc(names(a.to))}` : "")).join("")}</div></div>` : ""}
    <div class="block"><div class="sec-h">What I found</div><dl class="dl">${facts || "<dd class='empty'>Nothing yet.</dd>"}</dl></div>
    ${cites ? `<div class="block"><div class="sec-h">Used from your inbox</div>${cites}</div>` : ""}
    <div class="block"><div class="sec-h">Activity</div><div class="log">${p.audit.map((a) => `<div><span class="when">${esc(a.when)}</span><span><b>${esc(a.kind.replaceAll("_", " "))}</b> ${esc(summary(a))}</span></div>`).join("")}</div></div>`;
}
function openDrawer(tab, plan) {
  drawer.open = true; drawer.tab = tab || "next"; drawer.plan = plan || null;
  $("#drawer").classList.add("open"); $("#scrim").hidden = false; $("#drawer-toggle").classList.add("on"); renderDrawer();
}
function closeDrawer() { drawer.open = false; closeMenu(); $("#drawer").classList.remove("open"); $("#scrim").hidden = true; $("#drawer-toggle").classList.remove("on"); }

// ------------------------------------------------------------ sandbox controls
function focusPlan() {
  if (drawer.open && drawer.tab === "plans" && drawer.plan) return drawer.plan;
  const m = [...T.msgs].reverse().find((x) => x.planId && planRow(x.planId));
  return m ? m.planId : (S.plans[0] || {}).id;
}
async function sandbox(url, body) {
  const before = Object.fromEntries(S.plans.map((p) => [p.id, `${p.status}:${p.version}`]));
  try {
    const r = await api(url, body);
    await loadState();
    if (r.id) {
      if (r.proposal && r.waiting && r.waiting.type === "approval") narrate(r, { intro: "⚡ Heads up: your calendar changed, so I re-planned." });
    } else {
      for (const p of S.plans.filter((p) => before[p.id] && before[p.id] !== `${p.status}:${p.version}`)) {
        if (p.status === "awaiting_approval") narrate(await api(`/api/plans/${p.id}`), { intro: "⚡ Heads up: something changed, so I re-planned." });
        if (p.status === "done") say(`🏁 **${p.title || "Your event"}** has happened. That plan is finished.`, { event: true });
      }
    }
    await refreshSide();
  } catch (e) { await waitForServer(e); }
}
document.querySelectorAll("[data-adv]").forEach((b) => (b.onclick = () => sandbox("/api/sandbox/advance", { minutes: +b.dataset.adv })));
$("#next").onclick = () => sandbox("/api/sandbox/advance", { to_next: true });
const menu = $("#sim-menu");
const closeMenu = () => (menu.hidden = true);
$("#sim-toggle").onclick = (e) => { e.stopPropagation(); menu.hidden = !menu.hidden; };
document.addEventListener("click", (e) => { if (!menu.hidden && !menu.contains(e.target)) closeMenu(); });
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (!$("#modal").hidden) $("#modal").hidden = true; else if (!menu.hidden) closeMenu(); else if (drawer.open) closeDrawer();
});
$("#conflict").onclick = () => { closeMenu(); const id = focusPlan(); id ? sandbox("/api/sandbox/conflict", { plan_id: id }) : toast("Make a plan first."); };
$("#move").onclick = () => { closeMenu(); const id = focusPlan(); id ? sandbox("/api/sandbox/move", { plan_id: id }) : toast("Make a plan first."); };
document.querySelectorAll("[data-fault]").forEach((b) => (b.onclick = async () => {
  closeMenu(); await api("/api/sandbox/fault", { fault: b.dataset.fault });
  toast(`Armed: ${b.querySelector("b").textContent}. It happens on the next matching step.`); loadState();
}));
$("#restart").onclick = async () => { closeMenu(); await api("/api/sandbox/restart", {}); await waitForServer(); };
$("#reset").onclick = async () => {
  closeMenu(); await api("/api/sandbox/reset", {});
  T = { msgs: [], ask: null }; save(); OB = null; drawer.plan = null;
  await loadState(); await refreshSide(); toast("Reset: back to Monday morning with the sample week.");
};

// ------------------------------------------------------------ composer, drawer, modal
const input = $("#input");
const grow = () => { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 180) + "px"; };
input.addEventListener("input", grow);
input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("#composer").requestSubmit(); } });
$("#composer").onsubmit = (e) => { e.preventDefault(); const v = input.value; input.value = ""; grow(); send(v); input.focus(); };
$("#drawer-toggle").onclick = () => (drawer.open ? closeDrawer() : openDrawer());
$("#drawer-x").onclick = closeDrawer;
$("#scrim").onclick = closeDrawer;
document.querySelectorAll("[data-dtab]").forEach((b) => (b.onclick = () => { drawer.tab = b.dataset.dtab; drawer.plan = null; renderDrawer(); }));
$("#modal-x").onclick = () => ($("#modal").hidden = true);
$("#modal").onclick = (e) => { if (e.target.id === "modal") $("#modal").hidden = true; };
function modal(html) { $("#modal-body").innerHTML = html; $("#modal").hidden = false; }

async function waitForServer(err) {
  // A simulated crash kills the server mid-request. Wait for run.py to bring it back, then reload state.
  $("#restarting").hidden = false;
  for (let i = 0; i < 60; i++) {
    await new Promise((r) => setTimeout(r, 700));
    try { const h = await (await fetch("/api/health")).json(); if (h.boot_id !== bootId) { $("#restarting").hidden = true; await loadState(); await refreshSide(); return; } } catch (e) { /* still down */ }
  }
  $("#restarting").hidden = true;
  if (err) toast(err.message);
}

// ------------------------------------------------------------ boot
(async function boot() {
  await loadState();
  if (!S.plans.length && T.msgs.length) { T = { msgs: [], ask: null }; save(); } // sandbox was reset elsewhere
  if (!T.msgs.length && S.plans.length) {
    // First visit with existing plans: replay them into the chat so nothing is hidden.
    for (const row of [...S.plans].reverse()) {
      T.msgs.push({ role: "user", text: row.goal });
      narrate(await api(`/api/plans/${row.id}`), { fresh: true });
    }
  }
  render();
  await refreshSide();
  input.focus();
})();

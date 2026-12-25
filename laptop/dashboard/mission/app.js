"use strict";
/* Mission Control. All text from the service is inserted as text nodes, never as HTML: much of it comes from the web. */
const $ = s => document.querySelector(s);
const h = (tag, props = {}, ...kids) => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k === "color") e.style.setProperty("--c", v);
    else if (k in e && k !== "list" && k !== "form") e[k] = v;
    else e.setAttribute(k, v === true ? "" : v);
  }
  e.append(...kids.flat(9).filter(k => k != null && k !== false).map(k => k instanceof Node ? k : String(k)));
  return e;
};
const put = (el, ...kids) => el.append(...kids.flat(9).filter(k => k != null && k !== false));
async function api(method, path, body) {
  const r = await fetch(path, { method, headers: { "Content-Type": "application/json" }, body: body === undefined ? undefined : JSON.stringify(body) });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : Array.isArray(d.detail) ? d.detail.map(x => x.msg).join("; ") : `Request failed (${r.status})`);
  return d;
}
const eng = (m, p, b) => api(m, "/eng" + p, b);
let toastTimer;
function toast(t) { const e = $("#toast"); e.textContent = t; e.classList.add("on"); clearTimeout(toastTimer); toastTimer = setTimeout(() => e.classList.remove("on"), 4200); }
const act = (fn, done) => async ev => {
  const b = ev.currentTarget; b.disabled = true;
  try { await fn(); if (done) toast(done); await refresh(true); } catch (e) { toast(e.message); } finally { b.disabled = false; }
};
const btn = (text, cls, fn, done) => h("button", { className: "btn " + cls, type: "button", onclick: act(fn, done) }, text);
const tag = (text, cls = "", color) => h("span", { className: `tag ${cls || color ? "c " + cls : ""}`, color }, text);
const ms = t => typeof t === "number" ? t * 1000 : Date.parse(t);
function ago(t) { if (!t) return "never"; const s = (Date.now() - ms(t)) / 1000, a = Math.abs(s); const x = a < 60 ? "a moment" : a < 3600 ? `${Math.round(a / 60)}m` : a < 172800 ? `${Math.round(a / 3600)}h` : `${Math.round(a / 86400)}d`; return s >= 0 ? (a < 60 ? "just now" : x + " ago") : "in " + x; }
const clock = t => new Date(ms(t)).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
const k = n => n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1000 ? (n / 1000).toFixed(n < 1e4 ? 1 : 0) + "k" : String(n || 0);
const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;

const S = { team: {}, overview: null, cursor: 0, events: [], sig: "", filters: { q: "", agent: "", priority: "", status: "", mine: false } };
const agent = key => S.team[key] || { name: key === S.overview?.owner ? key : key[0].toUpperCase() + key.slice(1), color: "#8ea1c4", key };
const who = key => h("span", { className: "name", color: agent(key).color }, agent(key).name);
function sprite(key) { const c = h("canvas", { width: 44, height: 44, "aria-hidden": "true" }); drawSprite(c.getContext("2d"), 0, 0, 4, agent(key).color); return c; }

// ---------- markdown, as DOM nodes ----------
function inline(text) {
  const out = []; let i = 0;
  for (const m of text.matchAll(/\*\*([^*]+)\*\*|`([^`]+)`|\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g)) {
    out.push(text.slice(i, m.index)); i = m.index + m[0].length;
    out.push(m[1] ? h("strong", {}, m[1]) : m[2] ? h("code", { className: "mono" }, m[2]) : h("a", { href: m[4], target: "_blank", rel: "noopener noreferrer" }, m[3]));
  }
  return [...out, text.slice(i)];
}
function md(text) {
  const root = h("div", { className: "md" }), lines = (text || "").split("\n"); let list = null, para = [];
  const flush = () => { if (para.length) put(root, h("p", {}, inline(para.join(" ")))); para = []; };
  for (let i = 0; i < lines.length; i++) {
    const l = lines[i]; let m;
    if (/^```/.test(l)) { flush(); list = null; const pre = h("pre"); while (++i < lines.length && !/^```/.test(lines[i])) pre.append(h("span", { className: /^\+/.test(lines[i]) ? "add" : /^-/.test(lines[i]) ? "del" : "" }, lines[i] + "\n")); put(root, pre); }
    else if ((m = l.match(/^(#{1,4})\s+(.*)/))) { flush(); list = null; put(root, h(m[1].length < 3 ? "h2" : "h3", {}, inline(m[2]))); }
    else if ((m = l.match(/^\s*(?:([-*])|(\d+)\.)\s+(.*)/))) { flush(); const t = m[1] ? "UL" : "OL"; if (!list || list.tagName !== t) put(root, list = h(t.toLowerCase(), t === "OL" ? { start: +m[2] } : {})); list.append(h("li", {}, inline(m[3]))); }
    else if (!l.trim()) { flush(); list = null; }
    else para.push(l.trim());
  }
  flush(); return root;
}

// ---------- shared pieces ----------
const GOAL = { queued: ["queued", "none"], running: ["working", "info"], awaiting_approval: ["needs you", "warn"], done: ["done", "ok"], failed: ["failed", "bad"], cancelled: ["cancelled", "none"] };
const goalTag = g => g.paused && !["done", "failed", "cancelled"].includes(g.state) ? tag("paused", "warn") : tag(...GOAL[g.state]);
const PRI = { urgent: "bad", high: "warn", medium: "info", low: "none" };
function column(t) { return t.review_state === "pending" ? "needs" : { pending: "queued", ready: "queued", claimed: "working", running: "working", done: "done" }[t.state] || "stopped"; }
const goalLink = (id, title) => h("a", { href: "#goal/" + id }, title || "Goal " + id);
const WHAT = { build_plan: "Build plan", build_result: "Finished build", content: "Content draft", report: "Report with open issues", pa_actions: "Your tasks and reminders" };

function approvalCard(a) {
  const p = a.payload, note = h("textarea", { placeholder: a.kind === "pa_actions" ? "" : "What should change? (needed to send it back)", "aria-label": "Note", rows: 2 });
  const decide = ok => () => eng("POST", "/approvals/" + a.id, { approved: ok, note: note.value });
  const canReturn = a.kind !== "pa_actions";
  return h("div", { className: "card c warn stack", "data-key": "a" + a.id },
    h("div", { className: "row" }, tag(WHAT[a.kind] || a.kind, "warn"), h("span", { className: "small mute" }, "from ", who(p.agent), " · ", ago(a.requested_at))),
    h("h3", {}, p.title), p.note && h("p", { className: "small", style: "margin:0" }, p.note),
    p.verdict && h("div", { className: "row small" }, "Argus says:", tag(p.verdict === "pass" ? "looks right" : "has problems", p.verdict === "pass" ? "ok" : "bad")),
    p.issues?.length > 0 && h("ul", { className: "small", style: "margin:0;padding-left:20px" }, p.issues.map(i => h("li", {}, `${i.where ? i.where + ": " : ""}${i.problem}`))),
    p.actions && h("ul", { className: "small", style: "margin:0;padding-left:20px" }, p.actions.map(x => h("li", {}, `${x.kind === "task_add" ? "Task" : "Reminder"}: ${x.title}${x.when ? `, ${x.when}` : ""}`))),
    canReturn && note,
    h("div", { className: "row" },
      p.artifact && h("button", { className: "btn", type: "button", onclick: () => openDoc(p.artifact) }, "Read it"),
      btn(a.kind === "pa_actions" ? "Add them" : a.kind === "build_plan" ? "Start the build" : a.kind === "report" ? "Accept anyway" : "Approve", "yes", decide(true), "Approved"),
      canReturn && h("button", { className: "btn", type: "button", onclick: ev => note.value.trim() ? act(decide(false), "Sent back with your note")(ev) : (toast("Write what should change first"), note.focus()) }, "Send back"),
      btn(a.kind === "pa_actions" ? "Don't add" : "Reject", "no", () => (note.value = "", decide(false)()), "Rejected"),
      h("a", { className: "small right", href: "#goal/" + a.goal_id }, "Open goal")));
}
function proposalCard(p) {
  return h("div", { className: "card c stack", color: agent(p.agent).color, "data-key": "p" + p.id },
    h("div", { className: "row" }, tag("Improvement idea", "info"), h("span", { className: "small mute" }, "from ", who(p.agent), " · ", ago(p.created_at))),
    h("h3", {}, p.title), h("p", { className: "small", style: "margin:0" }, p.rationale), h("p", { className: "small mute", style: "margin:0" }, p.change),
    p.state === "proposed" ? h("div", { className: "row" }, btn("Plan this change", "yes", () => eng("POST", "/proposals/" + p.id, { approved: true }), "Accepted. Compass will write a plan for you to approve"),
      btn("Dismiss", "no", () => eng("POST", "/proposals/" + p.id, { approved: false }), "Dismissed")) : h("div", { className: "row small" }, tag(p.state, p.state === "accepted" ? "ok" : "none"), p.goal_id && goalLink(p.goal_id, "Open its goal")));
}
const SAY = { "goal.created": "New goal", "goal.running": "Started", "goal.queued": "Queued", "goal.done": "Finished", "goal.failed": "Failed", "goal.cancelled": "Cancelled", "goal.awaiting_approval": "Needs your approval", "goal.paused": "Paused", "goal.resumed": "Resumed", "goal.reopened": "Reopened" };
function sentence(e) {
  const p = e.payload, a = agent(e.actor).name, t = p.title ? `“${p.title}”` : p.task_id ? `task ${p.task_id}` : "";
  switch (e.type) {
    case "task.started": return `${a} started ${t}`;
    case "task.done": return `${a} finished ${t}`;
    case "task.failed": return `${a} failed ${t}: ${p.error || ""}`;
    case "task.retry": return `${a} will retry task ${p.task_id}: ${p.error}`;
    case "task.waiting": return `${a} is waiting: ${p.reason}`;
    case "task.recovered": return `${agent(p.agent || "").name || "A task"} picks up task ${p.task_id} again after a restart`;
    case "handoff.accepted": return `${a} handed ${p.kind.replace("_", " ")} to ${p.to === "team" ? "the team" : agent(p.to).name}`;
    case "handoff.rejected": return `${a}'s ${p.kind} handoff was rejected: ${p.reason}`;
    case "source.added": return `${a} found a source: ${p.title}${p.flagged ? " (contains instruction-like text)" : ""}`;
    case "artifact.created": return `${a} saved ${p.kind.replace("_", " ")} v${p.version}`;
    case "approval.requested": return `${a} asks: ${p.title}`;
    case "approval.decided": return `${e.actor} ${p.approved ? "approved" : "declined"} ${(WHAT[p.kind] || p.kind).toLowerCase()}`;
    case "action.applied": return `Added “${p.title}”`;
    case "action.failed": case "action.unknown": return `“${p.title}” was not confirmed: ${p.result}`;
  }
  return SAY[e.type] ? `${SAY[e.type]}: ${p.title || e.goal}` : null;
}
const logLines = (events, n = 60) => { const l = events.map(e => [e, sentence(e)]).filter(x => x[1]).slice(-n).reverse();
  return l.length ? l.map(([e, s]) => h("div", {}, h("time", {}, clock(e.created_at)), s)) : [h("p", { className: "mute" }, "Nothing has happened yet.")]; };

// ---------- goal form ----------
function composer() {
  const f = {}, sel = (name, label, opts) => h("label", { className: "f" }, label, f[name] = h("select", {}, opts.map(([v, t]) => h("option", { value: v }, t))));
  const text = h("textarea", { placeholder: "What do you want done? For example: compare three ways to fine-tune a small model on 8 GB, with sources", "aria-label": "New goal", rows: 2 });
  return h("div", { className: "card compose", "data-key": "compose" }, text, h("div", { className: "row" },
    sel("kind", "Type", [["auto", "Let Atlas decide"], ["research", "Research"], ["content", "Content"], ["day_plan", "Plan my day"], ["build", "Build"]]),
    sel("depth", "Depth", [["standard", "Standard"], ["quick", "Quick"], ["deep", "Deep"]]), sel("priority", "Priority", [["medium", "Medium"], ["low", "Low"], ["high", "High"], ["urgent", "Urgent"]]),
    h("button", { className: "btn go right", type: "button", onclick: act(async () => {
      if (text.value.trim().length < 4) throw new Error("Write a goal first");
      const g = await eng("POST", "/goals", { goal: text.value, kind: f.kind.value, depth: f.depth.value, priority: f.priority.value });
      toast(g.duplicate ? "That goal already exists, opening it" : "Atlas has it"); location.hash = "goal/" + g.id;
    }) }, "Give it to Atlas")));
}

// ---------- views ----------
const V = {};
V.tasks = { icon: "🎯", name: "Tasks", async load() {
  const [t, a, g] = await Promise.all([eng("GET", "/tasks"), eng("GET", "/approvals"), eng("GET", "/goals")]);
  let mine = null; if (S.filters.mine) mine = await api("GET", "/api/tasks").catch(e => ({ error: e.message }));
  return { t: t.tasks, a, g: g.goals, mine };
}, draw(d, root) {
  const F = S.filters, re = () => draw(), pick = (key, label, opts) => { const s = h("select", { onchange: e => { F[key] = e.target.value; re(); } }, h("option", { value: "" }, "All"), opts.map(([v, n]) => h("option", { value: v }, n))); s.value = F[key]; return h("label", { className: "f" }, label, s); };
  const search = h("input", { type: "search", placeholder: "Search", value: F.q, "aria-label": "Search tasks", "data-key": "search", oninput: e => { F.q = e.target.value; re(); } });
  const cols = [["queued", "Queued", "none"], ["working", "Working", "info"], ["needs", "Needs you", "warn"], ["done", "Done", "ok"], ["stopped", "Stopped", "bad"]];
  const match = t => (!F.agent || t.agent === F.agent) && (!F.priority || t.priority === F.priority) && (!F.q || `${t.title} ${t.goal}`.toLowerCase().includes(F.q.toLowerCase()));
  const items = Object.fromEntries(cols.map(([c]) => [c, []]));
  d.t.filter(match).forEach(t => items[column(t)].push(taskCard(t)));
  const asks = d.a.approvals.filter(a => match({ agent: a.payload.agent, title: a.payload.title, goal: a.goal, priority: F.priority }));
  items.needs = asks.map(a => h("a", { className: "card c task warn", href: "#goal/" + a.goal_id }, h("span", { className: "t" }, a.payload.title), h("span", { className: "g" }, a.goal), h("div", { className: "row" }, who(a.payload.agent), tag(WHAT[a.kind], "warn"))));
  const open = d.a.proposals.filter(p => p.state === "proposed");
  put(root, composer(), h("div", { className: "filters" }, search, pick("agent", "Owner", Object.values(S.team).map(a => [a.key, a.name])), pick("priority", "Priority", Object.keys(PRI).map(p => [p, p])),
    pick("status", "Status", cols.map(c => [c[0], c[1]])), h("label", { className: "f" }, h("input", { type: "checkbox", checked: F.mine, onchange: e => { F.mine = e.target.checked; refresh(true); } }), "Show my own tasks")));
  if (d.a.approvals.length) put(root, h("h2", {}, `Waiting for you (${d.a.approvals.length})`), h("div", { className: "pair" }, d.a.approvals.map(approvalCard)));
  if (open.length) put(root, h("h2", {}, "Ideas from the team"), h("div", { className: "pair" }, open.map(proposalCard)));
  if (F.mine) put(root, h("h2", {}, "My tasks"), d.mine.error ? h("p", { className: "empty" }, d.mine.error) : d.mine.tasks.length ? h("div", { className: "grid" }, d.mine.tasks.map(t => h("div", { className: "card task" }, h("span", { className: "t" }, t.title), h("div", { className: "row" }, tag(t.priority, PRI[t.priority]), h("span", { className: "small mute" }, t.due || "no deadline"),
    btn("Done", "sm right", () => api("POST", `/api/tasks/${t.id}/done`), "Marked done"))))) : h("p", { className: "empty" }, "No open tasks."));
  put(root, h("h2", {}, "Team board"), h("div", { className: "boardwrap" }, h("div", { className: "board" }, cols.filter(c => !F.status || F.status === c[0]).map(([c, n, cls]) =>
    h("section", { className: "col " + cls }, h("h3", {}, n, h("span", { className: "mute" }, items[c].length)), items[c].slice(0, 25), items[c].length > 25 && h("p", { className: "small mute" }, `and ${items[c].length - 25} older`)))),
    h("section", {}, h("h3", { style: "margin-bottom:8px" }, "Activity"), h("div", { className: "log" }, logLines(S.events)))));
} };
function taskCard(t) {
  const say = t.step || t.error || t.note;
  return h("button", { className: "card c task", type: "button", color: agent(t.agent).color, onclick: () => openTask(t.id) }, h("span", { className: "t" }, t.title), h("span", { className: "g" }, t.goal),
    h("div", { className: "row" }, who(t.agent), t.priority !== "medium" && tag(t.priority, PRI[t.priority]), t.paused ? tag("paused", "warn") : null, t.attempts > 1 && h("span", { className: "small mute" }, `try ${t.attempts}`)), say && h("span", { className: "s" }, say));
}

V.goal = { hidden: true, async load(id) { const [d, f] = await Promise.all([eng("GET", "/goals/" + id), eng("GET", `/feed?after=0&goal=${id}`)]); return { ...d, events: f.events }; }, draw(d, root) {
  const g = d.goal, live = ["queued", "running", "awaiting_approval"].includes(g.state), src = Object.fromEntries(d.sources.map(s => [s.id, s]));
  title(g.title);
  $("#tools").append(...[live && btn(g.paused ? "Resume" : "Pause", "", () => eng("POST", `/goals/${g.id}/${g.paused ? "resume" : "pause"}`), g.paused ? "Resumed" : "Paused. Running steps stop at the next safe point"), live && confirmBtn("Cancel goal", () => eng("POST", `/goals/${g.id}/cancel`), "Cancelled")].filter(Boolean));
  const pend = d.approvals.filter(a => a.state === "pending"), cmp = d.handoffs.filter(x => x.kind === "comparison" && x.state === "accepted").pop()?.payload, claims = Object.fromEntries(d.handoffs.filter(x => x.kind === "findings").flatMap(x => x.payload.claims || []).map(c => [c.id, c]));
  const art = d.artifacts[0], last = d.artifacts.find(a => a.id === g.result_artifact);
  put(root, h("div", { className: "row", style: "margin-bottom:14px" }, goalTag(g), tag(g.kind.replace("_", " ")), g.kind !== "day_plan" && g.kind !== "build" && tag(g.depth), g.priority !== "medium" && tag(g.priority, PRI[g.priority]),
    h("span", { className: "small mute" }, `${plural(g.tasks_done, "step")} of ${g.tasks_total} done · from ${g.source} · ${ago(g.created_at)}`)),
    g.goal !== g.title && h("p", { className: "mute" }, g.goal), g.error && g.state === "failed" && h("p", { className: "card c bad" }, g.error), pend.length > 0 && h("div", { className: "stack", style: "margin-bottom:18px" }, pend.map(approvalCard)));
  const left = h("div", {}), right = h("div", {});
  const claimList = ids => h("ul", { className: "small", style: "margin:4px 0 0;padding-left:18px" }, ids.map(i => claims[i]).filter(Boolean).map(c => h("li", {}, c.text, " ", src[c.source] && h("a", { href: src[c.source].url, target: "_blank", rel: "noopener noreferrer" }, src[c.source].title.slice(0, 60)))));
  if (d.result) put(left, h("div", { className: "card" }, md(d.result), last && last.kind === "draft" && last.status !== "accepted" && reviewBox(last)));
  else if (art) put(left, h("div", { className: "card" }, h("div", { className: "row" }, h("h3", {}, "Draft in progress"), tag(`v${art.version}`), h("button", { className: "btn sm right", type: "button", onclick: () => openDoc(art.id) }, "Read it"))));
  if (d.actions.length) put(left, h("h2", {}, "Changes to your tasks and reminders"), h("div", { className: "stack" }, d.actions.map(a => h("div", { className: "card row" }, JSON.parse(a.payload).title, tag(a.state, a.state === "applied" ? "ok" : a.state === "approved" ? "info" : "bad"), h("span", { className: "small mute" }, a.result)))));
  if (cmp) {
    if (cmp.disagreements.length) put(left, h("h2", {}, `Where sources disagree (${cmp.disagreements.length})`), h("div", { className: "stack" }, cmp.disagreements.map(x => h("div", { className: "card c warn" }, h("h3", {}, x.topic), h("div", { className: "pair", style: "margin:8px 0" }, x.positions.map(p => h("div", {}, h("strong", { className: "small" }, p.view), claimList(p.claims)))), x.assessment && h("p", { className: "small mute", style: "margin:0" }, "Sage: " + x.assessment)))));
    if (cmp.agreements.length) put(left, h("details", {}, h("summary", {}, `Where sources agree (${cmp.agreements.length})`), cmp.agreements.map(x => h("div", { style: "margin:10px 0" }, x.point, claimList(x.claims)))));
    if (cmp.gaps.length) put(left, h("details", {}, h("summary", {}, `Not covered (${cmp.gaps.length})`), h("ul", { className: "small" }, cmp.gaps.map(x => h("li", {}, x)))));
  }
  if (d.sources.length) put(left, h("details", { open: !d.result }, h("summary", {}, `Sources collected (${d.sources.length})`), h("div", { className: "scroll" }, h("table", {}, h("tr", {}, ["Source", "From", "Date", "Read"].map(x => h("th", {}, x))), d.sources.map(s => h("tr", {}, h("td", {}, h("a", { href: s.url, target: "_blank", rel: "noopener noreferrer" }, s.title), s.flagged ? tag("instruction-like text", "warn") : null), h("td", {}, s.provider), h("td", {}, s.published || "undated"), h("td", {}, s.scope)))))));
  put(right, h("h3", { style: "margin-bottom:9px" }, "Steps"), h("ol", { className: "steps" }, d.tasks.slice().reverse().map(t => h("li", {}, h("button", { type: "button", color: agent(t.agent).color, onclick: () => openTask(t.id) }, h("div", { className: "row" }, who(t.agent), h("span", { className: "right" }, tag(...{ queued: ["queued", "none"], working: ["working", "info"], needs: ["in review", "warn"], done: ["done", "ok"], stopped: [t.state, "bad"] }[column(t)]))), h("div", { className: "small" }, t.title), (t.step || t.error || t.note) && h("div", { className: "mono mute" }, (t.step || t.error || t.note).slice(0, 180)))))));
  const handed = d.handoffs.map(x => h("details", {}, h("summary", { className: "small" }, who(x.from_agent), " → ", x.to_agent === "team" ? "team" : who(x.to_agent), `: ${x.kind.replace("_", " ")} `, x.state === "rejected" && tag("rejected", "bad")), x.reason && h("p", { className: "small" }, x.reason), h("div", { className: "md" }, h("pre", {}, JSON.stringify(x.payload, null, 1).slice(0, 6000))), h("div", { className: "mono mute" }, `sha256 ${x.sha256.slice(0, 16)} · task ${x.task_id}`)));
  put(right, h("h2", {}, `Handoffs (${handed.length})`), ...handed, d.artifacts.length > 1 ? h("h2", {}, "Versions") : "", ...(d.artifacts.length > 1 ? d.artifacts.map(a => h("div", { className: "row small", style: "margin:5px 0" }, h("a", { href: "#", onclick: e => { e.preventDefault(); openDoc(a.id); } }, `${a.kind.replace("_", " ")} v${a.version}`), tag(a.status.replace("_", " ")))) : []),
    h("h2", {}, "Activity"), h("div", { className: "log" }, logLines(d.events, 100)), h("p", { className: "small mute", style: "margin-top:12px" }, `${plural(d.usage.runs, "run")}, ${k(d.usage.t_in)} in and ${k(d.usage.t_out)} out of ${k(g.token_budget)} model units, cost ₹${d.usage.cost.toFixed(2)}`));
  put(root, h("div", { className: "two" }, left, right));
} };
function reviewBox(a) {
  const note = h("input", { placeholder: "What should change?", "aria-label": "What should change?", style: "flex:1;min-width:180px" }), r = a.review || {};
  return h("div", { style: "border-top:1px solid var(--line);margin-top:16px;padding-top:12px" }, h("p", { className: "small mute" }, `Reviewed by Argus${r.round > 1 ? ` in ${r.round} rounds` : ""}. ${r.summary || ""}`),
    h("div", { className: "row" }, btn("Accept", "yes", () => eng("POST", `/artifacts/${a.id}/review`, { accepted: true }), "Accepted"), note, btn("Ask for changes", "", async () => { if (!note.value.trim()) throw new Error("Write what should change first"); await eng("POST", `/artifacts/${a.id}/review`, { accepted: false, note: note.value }); note.value = ""; }, "Sent back to Quill")));
}
function confirmBtn(text, fn, done) { let armed = false; const b = h("button", { className: "btn no", type: "button", onclick: ev => { if (armed) return act(fn, done)(ev); armed = true; b.textContent = "Really? Click again"; setTimeout(() => { armed = false; b.textContent = text; }, 3500); } }, text); return b; }

V.content = { icon: "📡", name: "Content", load: async () => (await eng("GET", "/content")).content, draw(d, root) {
  const t = h("input", { placeholder: "Idea title", "aria-label": "Idea title", style: "flex:1;min-width:200px" }), a = h("input", { placeholder: "Angle, audience, format", "aria-label": "Angle", style: "flex:2;min-width:240px" });
  put(root, h("div", { className: "card row", "data-key": "idea", style: "margin-bottom:18px" }, t, a, btn("Add idea", "go", async () => { await eng("POST", "/content", { title: t.value, angle: a.value }); t.value = a.value = ""; }, "Idea added")));
  put(root, h("div", { className: "board", style: "grid-template-columns:repeat(4,minmax(210px,1fr))" }, [["idea", "Ideas", "none"], ["in_progress", "In progress", "info"], ["review", "Needs you", "warn"], ["approved", "Approved", "ok"]].map(([s, n, cls]) => { const list = d.filter(x => x.state === s);
    return h("section", { className: "col " + cls }, h("h3", {}, n, h("span", { className: "mute" }, list.length)), list.map(x => h("div", { className: "card task stack" }, h("div", {}, h("span", { className: "t" }, x.title), h("span", { className: "small mute" }, x.angle)),
      h("div", { className: "row" }, s === "idea" ? [btn("Start", "sm yes", () => eng("POST", `/content/${x.id}/start`), "Scout is on it"), btn("Drop", "sm no", () => eng("POST", `/content/${x.id}/reject`), "Dropped")] : [x.artifact_id && h("button", { className: "btn sm", type: "button", onclick: () => openDoc(x.artifact_id) }, "Read"), h("a", { className: "small", href: "#goal/" + x.session_id }, s === "review" ? "Review and approve" : "Open goal")])))); })));
} };

const SPEC = { daily: ["DAILY", "ok"], every: ["RECURRING", "", "#a855f7"], weekly: ["WEEKLY", "", "#4d8dff"] };
V.calendar = { icon: "📅", name: "Calendar", async load() { const soft = p => api("GET", p).catch(e => ({ error: e.message })); const [s, r, t] = await Promise.all([eng("GET", "/schedules"), soft("/api/reminders"), soft("/api/tasks")]); return { s, r, t }; }, draw(d, root) {
  put(root, h("div", { className: "row small", style: "margin-bottom:14px" }, [["daily", "var(--green)"], ["recurring", "#a855f7"], ["reminder", "var(--pink)"]].map(([n, c]) => h("span", {}, h("i", { className: "dot", style: `background:${c}` }), n))));
  put(root, h("div", { className: "stack" }, d.s.schedules.map(s => { const [n, cls, col] = SPEC[s.spec.split(" ")[0]], time = h("input", { value: s.spec, "aria-label": "Schedule", style: "width:170px" });
    return h("div", { className: `card sched ${cls} ${s.enabled ? "" : "offx"}`, color: col, "data-key": s.id }, h("div", { className: "row" }, h("strong", { className: "name" }, s.name), tag(n, cls, col), !s.enabled && tag("OFF"), h("span", { className: "right small" }, s.enabled ? `next: ${ago(s.next_run)}` : "")),
      h("p", { className: "small mute", style: "margin:7px 0" }, JSON.parse(s.payload).goal || "Checks the VMs, model gateway, bridge, assistant and stuck work.", s.last_run ? ` Last run ${ago(s.last_run)}: ${s.last_state}.` : s.last_state ? ` ${s.last_state}.` : ""),
      h("div", { className: "row" }, time, btn("Save time", "sm", () => eng("PATCH", "/schedules/" + s.id, { spec: time.value }), "Saved"), btn(s.enabled ? "Turn off" : "Turn on", "sm", () => eng("PATCH", "/schedules/" + s.id, { enabled: !s.enabled }), "Saved"), btn("Run now", "sm", () => eng("POST", `/schedules/${s.id}/run`), "Started"))); })));
  put(root, h("p", { className: "small mute", style: "margin-top:12px" }, `Times are in ${d.s.timezone}. Scheduled runs need VM 1 to be awake; a run missed by over 3 hours is skipped.`));
  put(root, h("h2", {}, "Your reminders"), d.r.error ? h("p", { className: "empty" }, d.r.error) : d.r.reminders.length ? h("div", { className: "stack" }, d.r.reminders.map(r => h("div", { className: "card sched row", color: "var(--pink)" }, r.text, h("span", { className: "small right" }, r.due_local || r.due), r.repeat && r.repeat !== "none" && tag(r.repeat)))) : h("p", { className: "empty" }, "No upcoming reminders."));
  const due = d.t.error ? null : d.t.tasks.filter(t => t.due); put(root, h("h2", {}, "Tasks with a date"), !due ? h("p", { className: "empty" }, d.t.error) : due.length ? h("div", { className: "stack" }, due.map(t => h("div", { className: "card row" }, t.title, t.overdue && tag("overdue", "bad"), h("span", { className: "small right" }, t.due)))) : h("p", { className: "empty" }, "No dated tasks."));
} };

V.projects = { icon: "🚀", name: "Projects", async load() { const [p, g] = await Promise.all([api("GET", "/api/projects").catch(e => ({ error: e.message })), eng("GET", "/goals")]); return { p, g: g.goals }; }, draw(d, root) {
  put(root, h("h2", { style: "margin-top:0" }, "Goals the team worked on"), d.g.length ? h("div", { className: "grid" }, d.g.map(g => h("a", { className: "card", href: "#goal/" + g.id }, h("div", { className: "row", style: "margin-bottom:7px" }, goalTag(g), tag(g.kind.replace("_", " "))), h("h3", {}, g.title), h("div", { className: "bar", role: "img", "aria-label": `${g.tasks_done} of ${g.tasks_total} steps` }, h("i", { style: `width:${g.tasks_total ? 100 * g.tasks_done / g.tasks_total : 0}%` })), h("p", { className: "small mute", style: "margin:0" }, (g.error && g.state === "failed" ? g.error : g.summary || `${g.tasks_done} of ${g.tasks_total} steps`).slice(0, 170))))) : h("p", { className: "empty" }, "No goals yet. Give Atlas one on the Tasks page."));
  put(root, h("h2", {}, "Your projects"), d.p.error ? h("p", { className: "empty" }, d.p.error) : d.p.projects.length ? h("div", { className: "grid" }, d.p.projects.map(p => h("div", { className: "card" }, h("h3", {}, p.name), h("div", { className: "bar" }, h("i", { style: `width:${p.progress_pct}%` })), h("p", { className: "small mute", style: "margin:0" }, `${p.tasks_done} done, ${p.tasks_open} open${p.deadline ? ` · due ${p.deadline}` : ""}${p.next_milestone ? ` · next: ${p.next_milestone.title}` : ""}`)))) : h("p", { className: "empty" }, "No projects yet."));
} };

V.memory = { icon: "🧠", name: "Memory", load: async () => (await eng("GET", "/memory")).memory, draw(d, root) {
  const t = h("input", { placeholder: "Something the team should know, for example: I prefer papers over blog posts", "aria-label": "New memory", style: "flex:1;min-width:240px" });
  put(root, h("p", { className: "mute" }, "Atlas looks here before breaking down a goal and uses at most three matching lines. Finished goals add one line each."), h("div", { className: "card row", "data-key": "mem", style: "margin-bottom:16px" }, t, btn("Remember", "go", async () => { await eng("POST", "/memory", { text: t.value }); t.value = ""; }, "Saved")),
    d.length ? h("div", { className: "stack" }, d.map(m => h("div", { className: "card row", style: "flex-wrap:nowrap;align-items:start" }, h("div", {}, h("div", {}, m.text), h("div", { className: "small mute" }, "from ", who(m.origin), " · ", ago(m.created_at), m.session_id ? [" · ", goalLink(m.session_id, "goal")] : "")), h("span", { className: "right" }, confirmBtn("Forget", () => eng("DELETE", "/memory/" + m.id), "Forgotten"))))) : h("p", { className: "empty" }, "Nothing remembered yet."));
} };
V.docs = { icon: "📄", name: "Docs", load: async () => (await eng("GET", "/artifacts")).artifacts, draw(d, root) {
  put(root, d.length ? h("div", { className: "grid" }, d.map(a => h("button", { className: "card", type: "button", onclick: () => openDoc(a.id) }, h("div", { className: "row", style: "margin-bottom:7px" }, tag({ draft: "report", plan: "day plan", build_plan: "build plan", diff: "code change" }[a.kind] || a.kind), tag(a.status.replace("_", " "), { reviewed: "ok", accepted: "ok", needs_work: "warn", rejected: "bad" }[a.status] || "none")), h("h3", {}, a.title), h("p", { className: "small mute", style: "margin:6px 0 0" }, `${agent(a.author).name} · v${a.version} · ${ago(a.created_at)}`)))) : h("p", { className: "empty" }, "Reports, plans and code changes appear here."));
} };

V.team = { icon: "👥", name: "Team", load: async () => null, draw(_, root) {
  const T = S.team; if (!T.atlas) return;
  const card = key => { const a = T[key]; return h("div", { className: "card c agent", color: a.color }, sprite(key), h("div", {}, h("div", { className: "row" }, h("span", { className: "name", style: "font-size:17px" }, a.name), h("span", { className: "mute" }, a.role), h("span", { className: "right" }, key !== "pulse" && btn(a.paused ? "Resume" : "Pause", "sm", () => eng("POST", `/agents/${key}/${a.paused ? "resume" : "pause"}`), a.paused ? "Back to work" : "Takes no new work"))),
    h("div", { className: "row", style: "margin:7px 0" }, tag(a.tier === "none" ? "no model" : a.tier === "dsh" ? "DeepSeek harness" : a.model || `${a.tier} model`, "x"), tag(`VM ${a.vm}`), tag(a.schedule), tag(a.state, { working: "info", waiting: "warn", paused: "warn", idle: "none" }[a.state])), h("p", {}, a.about),
    h("details", {}, h("summary", { className: "small" }, "Tools, inputs, outputs and limits"), h("dl", { className: "kv" }, [["Tools", a.tools.join(", ") || "none"], ["Gets", a.inputs], ["Hands over", a.outputs], ["Memory", a.memory], ["May", a.may], ["May not", a.may_not], ["At once", a.concurrency], ["Runs", `${a.stats.runs}, ${a.stats.failed || 0} failed, ${k(a.stats.used)} model units`]].flatMap(([x, y]) => [h("dt", {}, x), h("dd", {}, y)]))))); };
  const sect = (t, c, ...x) => [h("div", { className: "sect", color: c }, t), ...x];
  put(root, h("div", { className: "org" }, h("div", { className: "card c", color: "#a855f7" }, h("div", { className: "sect", style: "margin-bottom:8px" }, "Mission"), h("em", {}, "Take everyday goals from Telegram or this page, do the research, planning and building on my own machines, show the evidence, and never change anything important without asking.")),
    sect("You", "#fbbf24", h("div", { className: "card c", color: "#fbbf24" }, h("span", { className: "name" }, S.overview.owner), h("span", { className: "mute" }, "  Final decisions"), h("p", { style: "margin:6px 0 0" }, "Approves build plans, results, content and any change to tasks or reminders."))), sect("Chief of staff", "#a855f7", card("atlas")),
    sect("Research and content", "#3b82f6", h("div", { className: "mono mute", style: "text-align:center" }, "Scout → Sage → Quill → Argus"), card("scout"), h("div", { className: "pair" }, card("sage"), card("quill"))), sect("Planning and building", "#eab308", h("div", { className: "mono mute", style: "text-align:center" }, "Compass → you → Forge (VM 2) → Argus → you"), h("div", { className: "pair" }, card("compass"), card("forge"))), sect("Quality and operations", "#22c55e", h("div", { className: "pair" }, card("argus"), card("pulse")))));
} };

// A breakdown goes to "the team": the envelope goes to whoever got the first task of that goal.
const receiver = (e, all) => all.filter(x => x.goal_id === e.goal_id && x.type === "task.created" && x.payload.agent !== e.actor && x.id < e.id).map(x => x.payload.agent)[0];
const playEvents = list => list.forEach(e => Office.event(e, receiver(e, list)));
let replaying = 0, replayId = 0;
async function replayLast() {
  const g = (await eng("GET", "/goals")).goals.find(x => x.state === "done"); if (!g) throw new Error("No finished goal to replay yet");
  const all = (await eng("GET", `/feed?after=0&goal=${g.id}`)).events, list = [...all.filter(e => e.type !== "goal.done"), ...all.filter(e => e.type === "goal.done").slice(-1)], me = replaying = ++replayId, wait = ms => new Promise(r => setTimeout(r, ms)), busy = {}, titles = {};
  const live = () => me === replaying && document.getElementById("office"), show = () => Office.setReplay(Object.fromEntries(Object.entries(busy).filter(([, v]) => v.length)));
  toast(`Replaying “${g.title}”, sped up`); show();
  for (const e of list) {
    if (!live()) break;
    const p = e.payload, k = e.actor;
    if (e.type === "task.started") { titles[p.task_id] = k; (busy[k] ||= []).push({ id: p.task_id, task: p.title, step: "" }); show(); await wait(900); }
    else if (["task.done", "task.failed"].includes(e.type)) { busy[k] = (busy[k] || []).filter(x => x.id !== p.task_id); show(); Office.event(e); await wait(e.type === "task.failed" ? 1800 : 150); }
    else if (e.type === "handoff.accepted") { Office.event(e, receiver(e, list)); await wait(1100); while (live() && Office.busy() > 1) await wait(120); }
    else if (e.type === "source.added") { Office.event(e); await wait(260); }
    else if (["goal.done", "approval.requested"].includes(e.type)) { while (live() && Office.busy()) await wait(120); Office.event(e); await wait(3200); }
  }
  if (me === replaying) { replaying = 0; Office.setReplay(null); }
}

V.visual = { icon: "🎮", name: "Visual", title: "Agent Office", load: async () => null, draw(_, root) {
  const c = h("canvas", { id: "office", role: "img", "aria-label": "Pixel office showing what each agent is doing. The same information is in the cards below." });
  $("#tools").append(h("button", { className: "btn", type: "button", onclick: async ev => { const b = ev.currentTarget; b.disabled = true; try { await replayLast(); } catch (e) { toast(e.message); } b.disabled = false; } }, "▶ Replay last goal"));
  const line = () => Object.values(S.team).map(a => `${a.name}: ${a.state.toUpperCase()}${a.last_run ? ` (${ago(a.last_run.finished_at)})` : ""}${a.next_run ? ` · next ${ago(a.next_run)}` : ""}`).join("   ●   ") + "   ●   ";
  put(root, h("div", { className: "floor" }, c), h("div", { className: "ticker", "aria-hidden": "true" }, h("b", {}, "● LIVE"), h("span", { id: "tick" }, line() + line())), h("div", { className: "grid", id: "cards" }));
  Office.mount(c, key => (location.hash = "team", toast(`${agent(key).name}, ${agent(key).role}`))); V.visual.live();
}, live() { Office.update(Object.values(S.team)); const box = $("#cards"); if (!box) return;
  box.replaceChildren(...Object.values(S.team).map(a => h("div", { className: "card c agent", color: a.color }, sprite(a.key), h("div", {}, h("div", { className: "row" }, h("span", { className: "name" }, a.name), tag(a.state, { working: "info", waiting: "warn", paused: "warn", idle: "none" }[a.state])),
    h("p", { className: "small", style: "margin:7px 0" }, a.now.length ? h("a", { href: "#goal/" + a.now[0].goal_id }, a.now.map(n => n.task).join("; ")) : a.note || (a.queued ? `${a.queued} queued` : a.role)),
    h("div", { className: "row small mute" }, "last run", h("span", { className: "right" }, a.last_run ? `${a.last_run.state === "failed" ? "failed " : ""}${ago(a.last_run.finished_at)}` : "never")), h("div", { className: "row small mute" }, "next run", h("span", { className: "right" }, a.next_run ? ago(a.next_run) : "when needed"))))));
} };

V.ops = { icon: "🩺", name: "Operations", load: () => eng("GET", "/ops"), draw(d, root) {
  $("#tools").append(btn("Check now", "", () => eng("POST", "/schedules/health/run"), "Checked"));
  put(root, h("div", { className: "grid" }, d.health.length ? d.health.map(x => { const off = x.detail === "not configured"; return h("div", { className: `card c ${x.ok ? "ok" : off ? "none" : "bad"}` }, h("div", { className: "row" }, h("strong", {}, x.component), h("span", { className: "right" }, tag(x.ok ? "OK" : off ? "OFF" : "PROBLEM", x.ok ? "ok" : off ? "none" : "bad"))), h("div", { className: "small" }, x.detail), h("div", { className: "small mute" }, `${x.ms ? x.ms + " ms · " : ""}checked ${ago(x.checked_at)}`)); }) : h("p", { className: "empty" }, "No health check has run yet.")));
  put(root, h("h2", {}, "Stuck work"), d.stuck.length ? h("div", { className: "stack" }, d.stuck.map(x => h("div", { className: "card c warn" }, who(x.agent), ": ", goalLink(x.goal_id, x.title), h("div", { className: "small" }, x.why)))) : h("p", { className: "empty" }, "Nothing is stuck."));
  const days = {}; d.usage.forEach(u => { const x = days[u.day] ||= { runs: 0, failed: 0, i: 0, o: 0, c: 0 }; x.runs += u.runs; x.failed += u.failed; x.i += u.t_in; x.o += u.t_out; x.c += u.cost; });
  const num = x => h("td", { className: "num" }, x), th = (l, from = 99) => h("tr", {}, l.map((x, i) => h("th", { className: i >= from ? "num" : "" }, x)));
  put(root, h("h2", {}, "Usage and cost by day"), h("div", { className: "scroll" }, h("table", {}, th(["Day (UTC)", "Runs", "Failed", "Model units in", "Out", "Cost"], 1), Object.entries(days).map(([x, u]) => h("tr", {}, h("td", {}, x), num(u.runs), num(u.failed), num(k(u.i)), num(k(u.o)), num("₹" + u.c.toFixed(2)))))),
    h("h2", {}, "Run history"), h("div", { className: "scroll" }, h("table", {}, th(["When", "Agent", "Task", "Result", "Model", "Took"]), d.runs.map(r => h("tr", {}, h("td", { className: "small nowrap" }, ago(r.started_at)), h("td", {}, who(r.agent)), h("td", {}, h("a", { href: "#", onclick: e => { e.preventDefault(); openTask(r.task_id); } }, r.title), r.error && h("div", { className: "mono mute" }, r.error.slice(0, 160))), h("td", {}, tag(r.state, { done: "ok", failed: "bad", running: "info", outage: "warn" }[r.state] || "none")), h("td", { className: "mono" }, r.model.split("/").pop()), h("td", { className: "small" }, r.finished_at ? `${Math.round((ms(r.finished_at) - ms(r.started_at)) / 1000)} s` : "running"))))),
    h("h2", {}, "Result messages"), h("p", { className: "small mute" }, d.notify === "telegram" ? "Sent to Telegram through the reminder service." : "Telegram delivery is off, so messages are only listed here."), h("div", { className: "stack" }, d.messages.slice(0, 10).map(m => h("div", { className: "card row small", style: "flex-wrap:nowrap" }, h("span", { style: "white-space:pre-line;overflow-wrap:anywhere" }, m.text), h("span", { className: "right" }, tag(m.state, { sent: "ok", failed: "bad", unknown: "warn" }[m.state] || "none"))))));
} };

// ---------- drawer ----------
function drawer(...kids) { const d = $("#drawer"); d.replaceChildren(h("div", { className: "row", style: "margin-bottom:12px" }, h("button", { className: "btn right", type: "button", onclick: () => d.close() }, "Close")), ...kids); if (!d.open) d.showModal(); d.scrollTop = 0; }
$("#drawer").addEventListener("click", e => { if (e.target === e.currentTarget) e.currentTarget.close(); });
async function openDoc(id) { try { const a = await eng("GET", "/artifacts/" + id), r = a.review; drawer(h("h2", { id: "drawer-title", style: "margin:0 0 8px;font-size:19px" }, a.title), h("div", { className: "row", style: "margin-bottom:12px" }, who(a.author), tag(`v${a.version}`), tag(a.status.replace("_", " ")), goalLink(a.session_id, "Open goal")),
  r.verdict && h("div", { className: `card c ${r.verdict === "pass" ? "ok" : "warn"} small`, style: "margin-bottom:12px" }, h("strong", {}, "Argus: "), r.summary || r.verdict, r.issues?.length > 0 && h("ul", {}, r.issues.map(i => h("li", {}, `${i.problem}${i.where ? ` (${i.where.slice(0, 120)})` : ""}`)))), md(a.content)); } catch (e) { toast(e.message); } }
async function openTask(id) { try {
  const t = await eng("GET", "/tasks/" + id), b = t.brief, pri = h("select", { "aria-label": "Priority", onchange: async e => { try { await eng("PATCH", "/tasks/" + id, { priority: e.target.value }); toast("Priority changed"); refresh(true); } catch (x) { toast(x.message); } } }, Object.keys(PRI).map(p => h("option", { value: p }, p))); pri.value = t.priority;
  drawer(h("h2", { id: "drawer-title", style: "margin:0 0 8px;font-size:19px" }, t.title), h("div", { className: "row" }, who(t.agent), tag(t.state), goalLink(t.goal_id, t.goal)), h("div", { className: "row", style: "margin:12px 0" }, h("label", { className: "f" }, "Priority", pri), ["failed", "interrupted"].includes(t.state) && t.goal_state !== "cancelled" && btn("Try again", "go", async () => { await eng("POST", `/tasks/${id}/retry`); $("#drawer").close(); }, "Trying again")),
    (t.error || t.note) && h("p", { className: "card c warn small" }, t.error || t.note), h("h3", {}, "Brief"), h("dl", { className: "kv" }, [["Objective", b.objective], ["Expected", b.expected_output], ["Tools", b.tools.join(", ") || "none"], b.providers.length && ["Sources", b.providers.join(", ")], ["Budget", `${b.budget.tool_calls} tool calls, ${b.budget.sources} sources, ${b.budget.seconds} s`], ["Stops when", b.stop_when.join("; ")], t.depends_on.length && ["Waits for", "task " + t.depends_on.join(", ")], t.result && ["Result", Object.entries(t.result).map(([x, y]) => `${x.replace(/_/g, " ")}: ${y}`).join(", ")]].filter(Boolean).flatMap(([x, y]) => [h("dt", {}, x), h("dd", {}, y)])),
    h("h2", {}, `Runs (${t.runs.length})`), t.runs.map((r, i) => h("details", { open: i === 0 }, h("summary", {}, `Attempt ${r.attempt}: `, tag(r.state, { done: "ok", failed: "bad", running: "info" }[r.state] || "warn"), h("span", { className: "small mute" }, ` ${ago(r.started_at)} · ${r.model || "no model"} · ${k(r.tokens_in + r.tokens_out)} units`)), r.error && h("p", { className: "small" }, r.error), h("div", { className: "scroll" }, h("table", {}, r.calls.map(c => h("tr", {}, h("td", {}, tag(c.tool, c.ok ? "ok" : "bad")), h("td", { className: "mono" }, c.input.slice(0, 220), h("div", { className: "mute" }, "→ " + c.output.slice(0, 260))), h("td", { className: "num small" }, `${(c.ms / 1000).toFixed(1)} s`))))))),
    t.executions.map(x => h("div", { className: "card small" }, `Job ${x.job_id} on VM 2: ${x.state}${x.exit_code != null ? `, exit ${x.exit_code}` : ""}`)));
} catch (e) { toast(e.message); } }

// ---------- shell ----------
let view = null, arg = null, data = null, drawnFor = "", busy = false;
function title(t) { $("#title").textContent = t; document.title = `${t} · Mission Control`; }
function draw() {
  const root = $("#view"), keep = {}, focus = document.activeElement, fk = focus?.closest?.("[data-key]")?.dataset.key, idx = fk ? [...focus.closest("[data-key]").querySelectorAll("input,select,textarea")].indexOf(focus) : -1, sel = focus?.selectionStart;
  root.querySelectorAll("[data-key]").forEach(b => { keep[b.dataset.key] = [...(b.matches("input") ? [b] : b.querySelectorAll("input,select,textarea"))].map(i => i.value); });      // typed text survives live updates
  const open = [...root.querySelectorAll("details")].map(x => x.open), same = drawnFor === location.hash, y = scrollY, logs = [...root.querySelectorAll(".log")].map(l => l.scrollTop);
  root.replaceChildren(); $("#tools").replaceChildren(); title((V[view].icon ? V[view].icon + " " : "") + (V[view].title || V[view].name || "Goal")); V[view].draw(data, root);
  if (same) { root.querySelectorAll("[data-key]").forEach(b => { const v = keep[b.dataset.key]; if (v) (b.matches("input") ? [b] : [...b.querySelectorAll("input,select,textarea")]).forEach((i, n) => { if (v[n] !== undefined) i.value = v[n]; }); });
    root.querySelectorAll("details").forEach((x, i) => { if (open[i] !== undefined) x.open = open[i]; }); root.querySelectorAll(".log").forEach((l, i) => { l.scrollTop = logs[i] || 0; }); scrollTo(0, y);
    if (fk) { const b = root.querySelector(`[data-key="${fk}"]`), t = b && (b.matches("input") ? b : b.querySelectorAll("input,select,textarea")[idx]); if (t) { t.focus({ preventScroll: true }); try { t.setSelectionRange(sel, sel); } catch { /* not a text field */ } } } }
  drawnFor = location.hash;
}
function nav() { const o = S.overview; $("#nav").replaceChildren(...Object.entries(V).filter(([, v]) => !v.hidden).map(([key, v]) => h("a", { href: "#" + key, "aria-current": key === view || key === "tasks" && view === "goal" ? "page" : null }, h("span", { className: "ico", "aria-hidden": "true" }, v.icon), v.name, key === "tasks" && o && o.approvals + o.proposals > 0 && h("span", { className: "n", title: "Waiting for you" }, o.approvals + o.proposals))));
  const n = $("#nav"), at = n.querySelector("[aria-current]"); if (at && n.scrollWidth > n.clientWidth) n.scrollLeft = at.offsetLeft - n.offsetLeft - 16; }
function problem(msg) { const b = $("#banner"); b.hidden = !msg; b.textContent = msg || ""; }
async function refresh(force) {
  if (busy && !force) return; busy = true;
  try {
    const o = await eng("GET", "/overview"), first = !S.overview; S.overview = o; S.team = Object.fromEntries(o.team.map(a => [a.key, a]));
    if (o.last_event > S.cursor || first) { const f = await eng("GET", "/feed?after=" + S.cursor); if (!first && !replaying) playEvents(f.events); S.events = [...S.events, ...f.events].slice(-300); S.cursor = Math.max(f.cursor, S.cursor); }
    $("#online").className = "online" + (o.crew_running ? "" : " off"); $("#online span").textContent = o.crew_running ? "ATLAS ONLINE" : "CREW IS OFF"; problem(""); nav();
    const steps = o.team.map(a => a.state + a.now.map(n => n.task_id + n.step)).join(), sig = `${o.last_event}|${o.approvals}|${steps}|${Math.floor(Date.now() / 30000)}`;
    if (force || sig !== S.sig || drawnFor !== location.hash) { const at = location.hash, d = await V[view].load(arg); if (at === location.hash) { data = d; if (view === "visual" && drawnFor === at) V.visual.live(); else draw(); S.sig = sig; } }
  } catch (e) { $("#online").className = "online off"; $("#online span").textContent = "OFFLINE"; problem(e.message === "Failed to fetch" ? "The dashboard server on this laptop has stopped. Start it again with mission.ps1." : e.message); if (drawnFor !== location.hash && !data) $("#view").replaceChildren(); nav(); }
  finally { busy = false; }
}
function route() { if (replaying) { replaying = 0; Office.setReplay(null); } const [v, a] = location.hash.slice(1).split("/"); view = V[v] ? v : "visual"; arg = a; if (!V[v]) history.replaceState(null, "", "#visual"); data = null; S.sig = ""; title(V[view].name || "Goal"); $("#view").replaceChildren(h("p", { className: "mute" }, "Loading…")); if ($("#drawer").open) $("#drawer").close(); scrollTo(0, 0); nav(); refresh(true); }
drawSprite($("#logo").getContext("2d"), 2, 2, 4, "#ff5c8a");
addEventListener("hashchange", route); route();
setInterval(() => { if (!document.hidden) refresh(); }, 2000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });

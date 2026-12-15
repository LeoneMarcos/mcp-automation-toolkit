// My Harness UI. Plain browser JavaScript, no build step. Everything the model or the server sends
// is put on the page with textContent, never parsed as HTML.
//
// The conversation is rebuilt from the mission and its event log on every poll, as a list of
// keyed items. An item's node is only replaced when its signature changes, so a card the person
// is typing into (answers, a plan revision) is never thrown away under them.
"use strict";

const TOKEN = document.querySelector('meta[name="harness-token"]').content;
const $ = (id) => document.getElementById(id);
const S = { sections: {},
  cfg: null, base: null, mid: null, mission: null, events: [], after: 0, timer: null,
  nodes: new Map(), open: {}, files: {}, revising: false, busy: false, seen: 0, clock: null,
};

let BACKENDS, EFFORTS, PHASE;
function labels() {
  BACKENDS = { offline: T("Offline (test)"), ollama: "Ollama", lmstudio: "LM Studio", groq: T("Groq (cloud)") };
  EFFORTS = { low: T("Low"), medium: T("Medium"), high: T("High") };
  PHASE = {
    scoping: T("Assessing scope"), clarifying: T("Waiting for answers"), planning: T("Building the plan"),
    awaiting_approval: T("Awaiting approval"), executing: T("Executing"), validating: T("Validating"),
    paused: T("Paused"), done: T("Completed"), failed: T("Failed"), cancelled: T("Cancelled"),
  };
}
labels();
const TERMINAL = ["done", "failed", "cancelled"];
const WORKING = ["scoping", "planning", "executing", "validating"];
const IDLE = ["paused", "awaiting_approval", "clarifying"];
// ---- small DOM helpers ------------------------------------------------------------------------
function h(tag, props, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") e.className = v;
    else if (k === "text") e.textContent = v;
    else if (k.startsWith("on")) e[k] = v;
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid !== undefined && kid !== null && kid !== false) e.append(kid);
  return e;
}
const NS = "http://www.w3.org/2000/svg";
function svgUse(href, cls, label) {
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("class", cls);
  if (label) { svg.setAttribute("role", "img"); svg.setAttribute("aria-label", label); }
  else svg.setAttribute("aria-hidden", "true");
  if (href === "#mark") svg.setAttribute("viewBox", "0 0 32 32");
  const use = document.createElementNS(NS, "use");
  use.setAttribute("href", href);
  svg.append(use);
  return svg;
}
const icon = (name, cls) => svgUse("/static/icons.svg#" + name, "icon" + (cls ? " " + cls : ""));
const spinner = (cls) => icon("loader-circle", "spin " + (cls || ""));

function fmt(s) {
  s = Math.max(0, Math.round(s || 0));
  if (s < 60) return s + "s";
  if (s < 3600) return Math.floor(s / 60) + "min " + String(s % 60).padStart(2, "0") + "s";
  return Math.floor(s / 3600) + "h " + String(Math.floor((s % 3600) / 60)).padStart(2, "0") + "min";
}
const num = (n) => Math.round(n || 0).toLocaleString(locale);
const plural = (n, one, many) => n + " " + (n === 1 ? one : many);

// ---- server calls -----------------------------------------------------------------------------
// Errors come back as one short sentence. A validation dump from the server is never shown.
function friendly(status, data) {
  const d = data && data.detail;
  if (typeof d === "string" && d && status !== 403) return serverMessage(d);
  if (Array.isArray(d)) return T("Check the fields and try again.");
  if (status === 403) return T("Access denied. Reload the page.");
  if (status >= 500) return T("Harness error. Check the server log for details.");
  return T("Something went wrong. Try again.");
}
async function api(path, method = "GET", body, raw = false) {
  let r;
  try {
    r = await fetch("/harness" + path, {
      method,
      headers: { "content-type": "application/json", "x-harness-token": TOKEN },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new Error(T("Cannot connect to My Harness. Is it running?"));
  }
  const text = await r.text();
  if (raw && r.ok) return text;
  let data = null;
  try { data = JSON.parse(text); } catch { data = null; }
  if (!r.ok) throw new Error(friendly(r.status, data));
  return data;
}

// ---- model and folder pickers (the composer) --------------------------------------------------
function radios(host, name, options, selected, onchange) {
  host.replaceChildren();
  for (const [value, label] of Object.entries(options)) {
    const input = h("input", { type: "radio", name, value, checked: value === selected });
    input.onchange = () => onchange(value);
    host.append(h("label", {}, input, h("span", { text: label })));
  }
}
const chosen = (name) => document.querySelector("input[name=" + name + "]:checked").value;

function choice() {
  return { backend: chosen("backend"), model: $("model").value.trim(), effort: chosen("effort") };
}
function modelText(backend, model) {
  return backend === "offline" ? BACKENDS.offline : model || BACKENDS[backend] + T(" (default)");
}
function shortPath(p) {
  const parts = String(p).split(/[\\/]+/).filter(Boolean);
  const sep = String(p).includes("\\") ? "\\" : "/";
  return parts.length <= 2 ? p : "…" + sep + parts.slice(-2).join(sep);
}

const defaultModel = (backend, cfg) => ({ ollama: cfg.ollama_model, lmstudio: cfg.lmstudio_model, groq: cfg.groq_model })[backend] || "";
async function pickBackend(backend) {
  const cfg = S.cfg;
  $("model").value = defaultModel(backend, cfg);
  $("model").disabled = backend === "offline";
  await loadModels();
  refreshComposer();
}
// The options and the count under them come from the same server answer: one option per model the
// server reports, every one selectable. (A <datalist> used to hold them, but the browser filters its
// suggestions by what the field already holds, so with a model filled in only that one was offered.)
// Only the newest request may fill the list, so opening the picker again or switching servers while
// an answer is on its way never leaves a stale or doubled list.
let modelsAsked = 0;
async function loadModels() {
  const backend = chosen("backend"), asked = ++modelsAsked, note = $("backendNote");
  showModels([]); note.textContent = "";
  if (backend === "offline") { note.textContent = T("Built-in test model. No server needed."); return; }
  note.textContent = T("Looking for models…");
  let r;
  try { r = await api("/models/" + backend); }
  catch (e) { if (asked === modelsAsked) note.textContent = e.message; return; }
  if (asked !== modelsAsked || backend !== chosen("backend")) return;
  showModels(r.models);
  note.textContent = r.error ? (backend === "groq" ? r.error : T("Cannot reach ") + BACKENDS[backend] + T(". Is it running?"))
    : plural(r.models.length, T("installed model"), T("installed models")) + T(". Select one or type a name.");
  if (backend === "groq") note.textContent += " " + T("Mission text and files are sent to Groq (cloud).");
}
function showModels(models) {
  const current = $("model").value.trim();
  $("models").replaceChildren(...models.map((name) => {
    const input = h("input", { type: "radio", name: "installedModel", value: name, checked: name === current });
    input.onchange = () => { $("model").value = name; refreshComposer(); };
    return h("label", { class: "choice" }, input, h("span", { class: "min-w-0 break-all", text: name }));
  }));
  $("models").hidden = !models.length;
}
function markInstalled() {
  const current = $("model").value.trim();
  for (const r of $("models").querySelectorAll("input")) r.checked = r.value === current;
}

function setBase(info) {
  S.base = info;
  $("base").value = info.base; $("base").removeAttribute("aria-invalid"); $("baseErr").textContent = "";
  $("baseKind").textContent = info.is_default ? T("Default") : T("Custom");
  $("baseReset").hidden = info.is_default;
  $("baseHint").textContent = T("Each mission gets its own folder at ") + info.layout.replace("<title>-<id>", "‹" + T("title") + "›-‹id›") +
    T(". Enter an absolute path. Missing folders are created for future missions.");
  refreshComposer();
}
async function saveBase(path) {
  $("baseErr").textContent = ""; $("base").removeAttribute("aria-invalid");
  try { setBase(await api("/workspace", "PUT", { path })); togglePop("folderPop", false); return true; }
  catch (e) { $("baseErr").textContent = e.message; $("base").setAttribute("aria-invalid", "true"); return false; }
}

const POPS = { modelPop: "modelChip", folderPop: "folderChip" };
function togglePop(id, open) {
  const pop = $(id), on = open === undefined ? pop.hidden : open;
  for (const other of Object.keys(POPS)) if (other !== id && on) togglePop(other, false);
  pop.hidden = !on; $(POPS[id]).setAttribute("aria-expanded", String(on));
  if (on) (pop.querySelector("input:not([disabled]):not([type=radio])") || pop).focus?.();
}
function resetPickers() {
  const cfg = S.cfg;
  radios($("backend"), "backend", BACKENDS, cfg.backend, pickBackend);
  radios($("effort"), "effort", EFFORTS, cfg.effort, () => refreshComposer());
  $("model").value = defaultModel(cfg.backend, cfg);
  $("model").disabled = cfg.backend === "offline";
  loadModels();
}
function syncModelPop(m) {
  radios($("backend"), "backend", BACKENDS, m.backend, pickBackend);
  radios($("effort"), "effort", EFFORTS, m.effort, () => refreshComposer());
  $("model").value = m.model; $("model").disabled = m.backend === "offline";
  loadModels();
}
$("modelChip").onclick = (e) => {
  e.stopPropagation();
  const m = S.mission;
  if ($("modelPop").hidden && m && !TERMINAL.includes(m.phase)) syncModelPop(m);
  togglePop("modelPop");
};
$("modelApply").onclick = async () => {
  const m = S.mission; if (!m) return;
  $("modelApply").disabled = true;
  try { await api("/missions/" + m.id + "/model", "PUT", choice()); togglePop("modelPop", false); toast(T("Model updated for the next steps.")); poll(); }
  catch (e) { toast(e.message); }
  finally { $("modelApply").disabled = false; }
};
$("folderChip").onclick = (e) => { e.stopPropagation(); togglePop("folderPop"); };
for (const id of Object.keys(POPS)) $(id).addEventListener("click", (e) => e.stopPropagation());
$("model").oninput = () => { markInstalled(); refreshComposer(); };
$("baseSave").onclick = () => saveBase($("base").value);
$("base").onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); saveBase($("base").value); } };
$("baseReset").onclick = () => saveBase(null);

// ---- composer -------------------------------------------------------------------------------
// What Enter does depends on the open mission: start one, revise its plan, or nothing while the
// model works (then the button stops the mission instead).
function mode() {
  const m = S.mission;
  if (!m || TERMINAL.includes(m.phase)) return "new";
  if (m.phase === "awaiting_approval") return "revise";
  if (m.phase === "clarifying") return "answer";
  return "busy";
}
function refreshComposer() {
  if (!S.cfg || !S.base) return;
  const md = mode(), m = S.mission, input = $("input"), fresh = md === "new";
  const backend = fresh ? chosen("backend") : m.backend, model = fresh ? $("model").value.trim() : m.model;
  $("modelLabel").textContent = modelText(backend, model);
  $("modelChip").title = fresh ? T("Model and effort · ") + EFFORTS[chosen("effort")].toLowerCase()
    : T("Set at mission start · ") + modelText(m.backend, m.model) + T(" · effort ") + EFFORTS[m.effort].toLowerCase();
  $("folderLabel").textContent = fresh ? shortPath(S.base.base) : shortPath(m.workspace);
  $("folderChip").title = fresh ? T("Mission folders · ") + S.base.base : T("This mission’s folder · ") + m.workspace;
  // The model can be changed whenever nothing is running (paused, waiting for you). The folder
  // stays fixed for the mission, but it is always shown and openable in the bar above.
  const switchable = !fresh && IDLE.includes(m.phase);
  $("modelChip").disabled = !(fresh || switchable);
  $("folderChip").disabled = !fresh;
  $("modelApplyBox").hidden = fresh;
  if (switchable) $("modelChip").title = T("Change the model for the remaining steps · ") + modelText(m.backend, m.model);
  if (!fresh) togglePop("folderPop", false);
  if (!fresh && !switchable) togglePop("modelPop", false);

  input.disabled = md === "busy" || md === "answer";
  input.placeholder = {
    new: m ? T("Describe a new mission…") : T("Describe your mission…"),
    revise: T("Request a change to the plan…"),
    answer: T("Answer the questions above"),
    busy: m?.phase === "paused" ? T("Mission paused") : T("The model is working…"),
  }[md];
  $("send").hidden = md === "busy" || md === "answer";
  $("stop").hidden = md !== "busy" && md !== "answer";
  $("send").disabled = S.busy || input.disabled || !input.value.trim();
  $("send").setAttribute("aria-label", md === "revise" ? T("Request plan changes") : T("Start mission"));

  const hint = $("composerHint"); hint.replaceChildren();
  if (md === "new") {
    const change = h("button", { class: "cursor-pointer font-medium text-foreground underline-offset-2 hover:underline", type: "button", text: T("Change folder") });
    change.onclick = (e) => { e.stopPropagation(); togglePop("folderPop", true); };
    hint.append(h("span", { text: T("Files go to ") + S.base.layout.replace("<title>-<id>", "‹" + T("title") + "›-‹id›") + " · " }), change);
    hint.title = S.base.layout;
  } else {
    hint.title = "";
    hint.textContent = {
      revise: T("Enter sends feedback. Choose “Approve and run” on the plan to start."),
      answer: T("Answer the questions in the card above."),
      busy: T("You can stop anytime. Files already created stay in the mission folder."),
    }[md];
  }
}
function autosize() {
  const t = $("input"); t.style.height = "auto"; t.style.height = Math.min(t.scrollHeight, 240) + "px";
}
$("input").addEventListener("input", () => { autosize(); refreshComposer(); });
$("input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("composer").requestSubmit(); }
});
$("composer").addEventListener("submit", async (e) => {
  e.preventDefault();
  const text = $("input").value.trim(), md = mode();
  if ((S.mid && !S.mission) || !text || S.busy || md === "busy" || md === "answer") return;
  S.busy = true; refreshComposer();
  try {
    if (md === "revise") {
      await api("/missions/" + S.mid + "/revise", "POST", { feedback: text });
      S.revising = false;
    } else {
      const m = await api("/missions", "POST", { mission: text, ...choice() });
      openMission(m.id);
    }
    $("input").value = ""; autosize();
    if (md === "revise") poll();
  } catch (err) {
    toast(err.message);
  } finally {
    S.busy = false; refreshComposer();
  }
});
$("stop").onclick = async () => {
  $("stop").disabled = true;
  try { await api("/missions/" + S.mid + "/cancel", "POST"); poll(); }
  catch (e) { toast(e.message); }
  finally { $("stop").disabled = false; }
};

// One line above the composer for errors from the composer itself.
let toastTimer = null;
function toast(text) {
  const st = $("status");
  st.hidden = false;
  $("thinkingTime").hidden = true;
  $("statusIcon").replaceChildren(icon("circle-alert", "text-destructive"));
  $("statusDoing").textContent = text; $("statusDetail").textContent = ""; $("statusDetail").dataset.base = ""; S.clock = null;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => renderStatus(), 6000);
}

// ---- conversation pieces --------------------------------------------------------------------
function agent(...kids) {
  return h("div", { class: "msg-agent" }, svgUse("#mark", "mt-0.5 size-7 shrink-0 text-foreground", "My Harness"),
    h("div", { class: "msg-body" }, ...kids));
}
function user(...kids) {
  return h("div", { class: "flex flex-col items-end gap-1.5" }, h("div", { class: "msg-user" }, ...kids));
}
function note(ic, text, cls) {
  return h("div", { class: "note" + (cls ? " " + cls : "") }, icon(ic, "size-3.5"), h("span", { text }));
}
function thoughts(list, open) {
  if (!list.length) return null;
  const d = h("details", { class: "group/t" },
    h("summary", { class: "flex cursor-pointer list-none items-center gap-1.5 text-[13px] text-muted-foreground hover:text-foreground" },
      icon("brain", "size-3.5"), h("span", { text: T("Model reasoning") }), icon("chevron-down", "size-3.5 transition-transform group-open/t:rotate-180")),
    h("div", { class: "mt-2 space-y-2" }, list.map((t) => h("p", { class: "thinking", text: t }))));
  d.open = !!open;
  return d;
}
function cardHead(ic, title, badge, extra) {
  return h("div", { class: "chat-card-head" }, icon(ic, "text-muted-foreground"),
    h("h3", { class: "chat-card-title", text: title }), badge || null,
    extra ? h("span", { class: "meta ml-auto", text: extra }) : null);
}
const badge = (text, solid) => h("span", { class: "badge" + (solid ? " badge-solid" : ""), text });

function missionMeta(m) {
  return h("div", { class: "flex flex-wrap justify-end gap-x-3 gap-y-0.5 text-[12px] text-muted-foreground" },
    h("span", { class: "inline-flex items-center gap-1" }, icon("cpu", "size-3"),
      h("span", { text: modelText(m.backend, m.model) + T(" · effort ") + EFFORTS[m.effort].toLowerCase() })),
    h("span", { class: "inline-flex min-w-0 items-center gap-1", title: m.workspace }, icon("folder", "size-3"),
      h("span", { class: "break-all", text: m.workspace })));
}

function scopeMessage(summary, assumptions, thought, asking) {
  return agent(
    thoughts(thought),
    h("p", { text: summary || T("I understand the mission.") }),
    assumptions && assumptions.length ? h("div", { class: "space-y-1" },
      h("p", { class: "text-[13px] font-medium text-muted-foreground", text: T("Assumptions") }),
      h("ul", { class: "list-disc space-y-0.5 pl-5 text-sm text-muted-foreground" }, assumptions.map((a) => h("li", { text: a })))) : null,
    h("p", { class: "text-sm text-muted-foreground", text: asking ? T("I need a few details before planning.") : T("Ready to plan.") }));
}

// One question is one fieldset. A choice question lists its options as radios (or checkboxes when
// the model marked it multiple) plus a last "Another answer" option; that option reveals the one
// text field and typing in the field selects it. The field is the only free-text mechanism, and
// what is typed there is the answer, word for word.
const OTHER = "__other__";
function questionField(q, submit) {
  const choices = q.options.length > 0, multi = choices && q.multiple === true;
  const kind = multi ? "checkbox" : "radio", name = "q-" + q.id;
  const group = h("fieldset", { class: "space-y-2", "data-id": q.id, "data-multiple": multi ? "true" : "false" },
    h("legend", { class: "mb-2 text-sm font-medium", text: q.text }),
    multi ? h("p", { class: "text-[12px] text-muted-foreground", text: T("Select all that apply") }) : null);
  const free = h("input", { class: "field", type: "text", maxlength: "500", name: name + "-text",
    placeholder: T("Your answer"), "aria-label": T("Free text answer · ") + q.text, hidden: choices });
  free.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); submit(); } };
  if (!choices) { group.append(free); return group; }
  let byArrow = false;
  const option = (value, label) => {
    const input = h("input", { type: kind, name, value });
    input.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); input.click(); } };
    group.append(h("label", { class: "choice" }, input, h("span", { text: label })));
    return input;
  };
  for (const o of q.options) option(o, o);
  const other = option(OTHER, T("Another answer (specify)"));
  const sync = (focus) => {
    free.hidden = !other.checked;
    if (!other.checked) free.value = "";   // text exists only while "Another answer" is selected
    else if (focus && !byArrow) free.focus();
  };
  group.addEventListener("keydown", (e) => { byArrow = e.key.startsWith("Arrow"); });
  group.addEventListener("pointerdown", () => { byArrow = false; });
  group.addEventListener("change", () => sync(true));
  free.oninput = () => { if (!other.checked) other.checked = true; sync(false); };
  group.append(free);
  return group;
}

// The answer the person gave: typed text wins over a pick; a multi-select question gives a list.
function readAnswer(group) {
  const text = group.querySelector("input[type=text]").value.trim();
  const picked = [...group.querySelectorAll("input:checked")].map((i) => i.value).filter((v) => v !== OTHER);
  if (group.dataset.multiple === "true") return text ? [...picked, text] : picked;
  return text || picked[0] || "";
}

function questionCard(questions, live) {
  const card = h("div", { class: "chat-card" }, cardHead("info", T("Questions"), live ? badge(T("Your input needed"), true) : badge(T("Answered"))));
  const body = h("div", { class: "chat-card-body space-y-5" });
  if (!live) {
    body.append(h("ul", { class: "list-disc space-y-1 pl-5 text-sm text-muted-foreground" }, questions.map((q) => h("li", { text: q.text }))));
    card.append(body);
    return agent(card);
  }
  const err = h("p", { class: "error", role: "alert" });
  const send = h("button", { class: "btn", type: "button" }, icon("arrow-up"), h("span", { text: T("Submit answers") }));
  const submit = async () => {
    if (send.disabled) return;
    const answers = {}; err.textContent = "";
    for (const group of body.querySelectorAll("fieldset[data-id]")) {
      const value = readAnswer(group);
      if (!value.length) {
        err.textContent = T("Answer every question.");
        (group.querySelector("input[type=text]:not([hidden])") || group.querySelector("input")).focus();
        return;
      }
      answers[group.dataset.id] = value;
    }
    send.disabled = true;
    try { await api("/missions/" + S.mid + "/answers", "POST", { answers }); poll(); }
    catch (e) { err.textContent = e.message; send.disabled = false; }
  };
  send.onclick = submit;
  for (const q of questions) body.append(questionField(q, submit));
  card.append(body, h("div", { class: "chat-card-foot" }, send, err));
  return agent(card);
}

function answersBubble(pairs) {
  return user(h("div", { class: "space-y-2" }, pairs.map((p) => h("div", {},
    h("p", { class: "text-[12px] text-muted-foreground", text: p.question }), h("p", { text: p.answer })))));
}

function planCard(m, thought) {
  const p = m.plan, e = p.estimates, live = m.phase === "awaiting_approval";
  const state = live ? badge(T("Awaiting approval"), true) : m.approved_hash === m.plan_hash ? badge(T("Approved")) : badge(T("Not approved"));
  if (!live && m.approved_hash === m.plan_hash && ["executing", "validating"].includes(m.phase)) {
    return agent(thoughts(thought), h("p", { class: "text-sm text-muted-foreground", text: p.goal }));
  }
  const card = h("div", { class: "chat-card" },
    cardHead("list-checks", T("Plan"), state, plural(e.task_count, T("task"), T("tasks")) + " · ≈ " + fmt(e.seconds) + " · ≈ " + num(e.tokens) + " tokens"));
  const per = Object.fromEntries(e.per_task.map((x) => [x.task_id, x]));
  const tasks = h("ol", { class: "space-y-3" }, p.tasks.map((t) => {
    const est = per[t.id];
    const more = [];
    if (t.subtasks.length) more.push(h("ul", { class: "list-disc space-y-0.5 pl-5" }, t.subtasks.map((s) => h("li", { text: s }))));
    if (t.done_when.length) more.push(h("p", { text: T("Done when · ") + t.done_when.join("; ") }));
    if (t.why) more.push(h("p", { text: T("Why · ") + t.why }));
    const det = more.length ? h("details", { class: "group/d mt-1" },
      h("summary", { class: "inline-flex cursor-pointer list-none items-center gap-1 text-[13px] text-muted-foreground hover:text-foreground" },
        h("span", { text: T("Details") }), icon("chevron-down", "size-3.5 transition-transform group-open/d:rotate-180")),
      h("div", { class: "mt-1.5 space-y-1 text-[13px] text-muted-foreground" }, more)) : null;
    return h("li", { class: "flex gap-3" },
      h("span", { class: "mt-0.5 grid size-6 shrink-0 place-items-center rounded-full border font-mono text-[11px] text-muted-foreground", text: String(t.id) }),
      h("div", { class: "min-w-0 flex-1" },
        h("div", { class: "flex flex-wrap items-baseline justify-between gap-x-3" },
          h("p", { class: "font-medium", text: t.title }),
          est ? h("span", { class: "meta tabular-nums", text: "≈ " + fmt(est.seconds) }) : null),
        h("p", { class: "text-sm text-muted-foreground", text: t.objective }), det));
  }));
  const body = h("div", { class: "chat-card-body space-y-5" },
    h("div", { class: "space-y-1" }, h("p", { class: "text-[13px] font-medium text-muted-foreground", text: T("Goal") }), h("p", { class: "font-medium", text: p.goal })),
    p.assumptions.length ? h("p", { class: "text-[13px] text-muted-foreground", text: T("Assumptions · ") + p.assumptions.join(" · ") }) : null,
    tasks,
    p.entry_point ? h("div", { class: "flex flex-wrap items-baseline gap-x-2 text-sm" },
      h("span", { class: "font-medium", text: T("Entry point") }),
      h("code", { class: "break-all", text: p.entry_point })) : null,
    h("div", { class: "space-y-2 rounded-lg bg-muted/60 px-3.5 py-3" },
      h("p", { class: "text-[13px] font-medium", text: T("Completion criteria") }),
      h("ul", { class: "space-y-1" }, p.criteria.map((c) => h("li", { class: "flex gap-2 text-sm" }, icon("check", "mt-[3px] size-3.5 text-muted-foreground"),
        h("span", { class: "min-w-0" }, c.description, (c.path || c.command) ? h("span", { class: "ml-1.5 font-mono text-[12px] break-all text-muted-foreground", text: c.path || c.command }) : null))))),
    h("p", { class: "text-[12px] text-muted-foreground", text: T("Speed ") + (e.basis === "measured" ? T("measured on this machine") : T("default")) + ": " + e.tokens_per_second + " tokens/s. " +
      T("No usage limits: the mission runs until every criterion passes or you stop it.") }));
  card.append(body);
  if (live) {
    const err = h("p", { class: "error basis-full", role: "alert" });
    const approve = h("button", { class: "btn", type: "button" }, icon("check"), h("span", { text: T("Approve and run") }));
    const ask = h("button", { class: "btn btn-outline", type: "button", "aria-expanded": String(S.revising) }, icon("pencil"), h("span", { text: T("Request changes") }));
    const cancel = h("button", { class: "btn btn-ghost sm:ml-auto", type: "button", text: T("Cancel mission") });
    approve.onclick = async () => {
      approve.disabled = true; err.textContent = "";
      try { await api("/missions/" + S.mid + "/approve", "POST", { call_id: m.pending.id, plan_hash: m.pending.plan_hash }); poll(); }
      catch (x) { err.textContent = x.message; approve.disabled = false; }
    };
    ask.onclick = () => { S.revising = !S.revising; render(); if (S.revising) $("input").focus(); };
    cancel.onclick = async () => {
      try { await api("/missions/" + S.mid + "/cancel", "POST"); poll(); } catch (x) { err.textContent = x.message; }
    };
    card.append(h("div", { class: "chat-card-foot" }, approve, ask, cancel, err));
    if (S.revising) card.append(h("p", { class: "border-t px-4 py-2.5 text-[13px] text-muted-foreground", text: T("Describe what to change in the message box and press Enter.") }));
  }
  return agent(thoughts(thought), h("p", { text: live ? T("Review the plan. Execution starts only after you approve.") : T("Mission plan") }), card);
}

function toolRow(d) {
  const args = Object.entries(d.args || {}).map(([k, v]) => k + "=" + (typeof v === "string" ? v : JSON.stringify(v))).join(" ");
  return h("div", { class: "tool-row" + (d.ok ? "" : " text-destructive") },
    icon(d.ok ? "terminal" : "circle-x", "relative top-[2px] size-3.5 shrink-0"),
    h("span", { class: "min-w-0 break-all" }, h("span", { class: d.ok ? "font-medium text-foreground" : "font-medium", text: d.name }),
      args ? " " + (args.length > 140 ? args.slice(0, 140) + "…" : args) : "",
      h("span", { class: "text-muted-foreground", text: " · " + (d.ok ? d.ms + " ms" : T("failed") + (d.error ? ": " + d.error.slice(0, 120) : "")) })));
}
function strategyName(strategy) {
  return {direct: T("Targeted fix"), isolate: T("Isolate the cause"),
    split: T("Break into smaller steps"), replace: T("Try a different implementation")}[strategy];
}

function pauseCard(m) {
  const resume = h("button", { type: "button", class: "btn" }, icon("rotate-ccw"), T(m.approved_hash ? "Continue" : "Resume"));
  resume.onclick = async () => {
    resume.disabled = true;
    try { await api("/missions/" + m.id + "/resume", "POST", { pause_id: m.pause_id }); poll(); }
    catch (e) { toast(e.message); resume.disabled = false; }
  };
  return agent(h("div", { class: "chat-card" },
    cardHead("circle-pause", T("Mission paused")),
    h("div", { class: "chat-card-body space-y-2" },
      h("p", { class: "font-medium", text: serverMessage(m.error || "") }),
      h("p", { class: "text-sm text-muted-foreground", text: m.approved_hash ?
        T("Continue from the saved point: same approved plan, finished steps and files are kept.") :
        T("Resume planning. Execution still requires your approval.") })),
    h("div", { class: "chat-card-foot" }, resume)));
}

// The harness asked for more evidence before accepting the self-test's conclusion.
function gapRow(gaps) {
  return h("div", { class: "tool-row text-destructive" },
    icon("circle-alert", "relative top-[2px] size-3.5 shrink-0"),
    h("span", { class: "min-w-0 break-words", text: T("Evidence missing · ") + gaps.map((c) => T(GAP[c] || c)).join("; ") }));
}
const GAP = {
  not_opened: "the page was not opened",
  no_screenshot: "no screenshot of the page",
  no_interaction: "its controls were not used",
  no_screenshot_after_interaction: "no screenshot after using the controls",
  no_gamepad: "the gamepad was not used",
  no_tools: "the delivery was not read or run",
  no_report: "no verification report",
};

const CONCLUSION = { works: "It works, by my own test", "does not work": "It does not work", "no report": "No verification report" };

function taskGroup(g, running) {
  const tools = g.entries.filter((x) => x.type === "tool").length;
  const stopped = g.end && g.end.stopped;
  const status = !g.end ? (running ? spinner("text-foreground") : icon("circle-pause", "text-muted-foreground"))
    : stopped ? icon("circle-alert", "text-destructive") : icon("circle-check", "text-foreground");
  const label = g.kind === "repair" ? T("Repair · attempt ") + g.attempt : g.kind === "selftest" ? T("Self-test · attempt ") + g.attempt : T("Task ") + g.task + (g.total ? T(" of ") + g.total : "");
  const details = h("details", { class: "group" });
  const summary = h("summary", {}, status,
    h("span", { class: "min-w-0 flex-1" },
      h("span", { class: "block text-[12px] text-muted-foreground", text: label }),
      h("span", { class: "block truncate font-medium", text: (g.description && T(g.description)) || (g.kind === "repair" ? T("Fixing ") + plural(g.failed, T("criterion"), T("criteria")) : g.kind === "selftest" ? T("Testing the delivery with my own tools") : g.title) })),
    h("span", { class: "meta shrink-0", text: plural(tools, T("action"), T("actions")) }), icon("chevron-down", "chev"));
  summary.onclick = () => { S.open[g.key] = !details.open; };
  const body = h("div", { class: "group-body" });
  if (g.strategy) body.append(
    h("p", { class: "text-sm font-medium", text: (g.repeated ? T("Strategy changed · ") : T("Strategy · ")) + strategyName(g.strategy) }),
    h("p", { class: "whitespace-pre-wrap break-words font-mono text-xs text-muted-foreground", text: checkDetail({kind:g.check_kind, detail:g.evidence}) }));
  for (const x of g.entries) body.append(x.type === "tool" ? toolRow(x.d) : x.type === "gaps" ? gapRow(x.gaps) : h("p", { class: "thinking", text: x.text }));
  if (running && !g.entries.length && !g.end) body.append(h("p", { class: "text-[13px] text-muted-foreground", text: T("Thinking through the first step…") }));
  if (g.end) {
    body.append(h("div", { class: "border-t pt-2 text-sm" + (stopped ? " text-destructive" : "") },
      h("span", { class: "font-medium", text: stopped ? T("Stopped · ") : g.kind === "selftest" ? T("Conclusion · ") : T("Result · ") }), stopped ? stopReason(String(stopped)) : g.kind === "selftest" ? (CONCLUSION[g.end.summary] ? T(CONCLUSION[g.end.summary]) : g.end.summary) : g.end.summary));
  }
  details.append(summary, body);
  details.open = S.open[g.key] ?? !g.end;
  return details;
}

function validationCard(v, last) {
  const passed = v.results.filter((r) => r.passed).length;
  const card = h("div", { class: "chat-card" },
    cardHead("shield-check", v.attempt > 1 ? T("Validation · attempt ") + v.attempt : T("Validation"), badge(v.passed ? T("Passed") : T("Failed checks"), v.passed),
      passed + T(" of ") + v.results.length + T(" criteria")),
    h("ul", { class: "chat-card-body space-y-2.5" }, v.results.map((r) => h("li", { class: "flex gap-2.5" },
      icon(r.unverified ? "circle-pause" : r.passed ? "circle-check" : "circle-x", "mt-[3px] " + (r.passed ? "text-foreground" : "text-destructive")),
      h("div", { class: "min-w-0 text-sm" }, h("p", { class: "font-medium", text: r.kind === "browser_runtime" ? T("Browser startup") : r.kind === "self_test" ? T("Self-test") : r.kind === "browser_flow" ? T("Interaction test") : r.kind === "static" ? T("Static check") + " · " + r.description : r.description }), h("p", { class: "whitespace-pre-wrap text-[13px] break-words " + (r.passed ? "text-muted-foreground" : "text-destructive"), text: (r.unverified ? T("Not verified") + " · " : "") + checkDetail(r) }))))));
  if (v.selftest) card.append(verificationReport(v));
  if (v.screenshot && v.after_screenshot) {
    // Before/after evidence of the interaction test, side by side.
    const src = "/harness/missions/" + S.mid + "/screenshot?attempt=" + v.attempt;
    const shot = (url, caption) => h("figure", { class: "min-w-0" },
      h("figcaption", { class: "mb-2 text-sm font-medium", text: caption }),
      h("a", { href: url, target: "_blank", rel: "noopener" },
        h("img", { src: url, class: "aspect-video w-full rounded-lg border", alt: caption })));
    card.append(h("div", { class: "border-t p-4" },
      h("p", { class: "mb-2 text-[13px] text-muted-foreground", text: T("Validation screenshot") + " · " + v.screenshot }),
      h("div", { class: "grid grid-cols-2 gap-3" },
        shot(src, T("Before the interaction")), shot(src + "&view=after", T("After the interaction")))));
  } else if (v.screenshot) {
    const src = "/harness/missions/" + S.mid + "/screenshot?attempt=" + v.attempt;
    card.append(h("figure", { class: "border-t p-4" },
      h("figcaption", { class: "mb-2 text-sm font-medium", text: T("Validation screenshot") + " · " + v.screenshot }),
      h("a", { href: src, target: "_blank", rel: "noopener" },
        h("img", { src, class: "aspect-video w-full rounded-lg border", alt: T("Validation screenshot") }))));
  } else if (v.screenshot === "") {
    card.append(h("p", { class: "border-t p-4 text-sm text-muted-foreground", text: T("Screenshot unavailable. Check Playwright and Chromium.") }));
  }
  const own = v.selftest && v.selftest.report;
  const text = v.passed ? (own ? T("The checks passed and my own test concluded that it works.") : T("Checked every completion criterion."))
    : last ? T("Some criteria were not met.")
    : own && !own.works ? T("My own test found a problem. I’ll fix what I diagnosed and test again.")
    : T("Some checks failed. I’ll make corrections and check again.");
  return agent(h("p", { text }), card);
}

// The executor's verification report, in its own words, with the captures of its session.
function verificationReport(v) {
  const st = v.selftest, report = st.report;
  const box = h("section", { class: "space-y-3 border-t p-4" },
    h("h4", { class: "text-sm font-semibold", text: T("Verification report") }));
  if (!report) {
    box.append(h("p", { class: "text-sm text-muted-foreground", text: st.browser === "unavailable" ? T("Self-test could not run: browser unavailable") : T("No self-test report") }));
    return box;
  }
  const list = (title, lines) => {
    if (!lines.length) return;
    box.append(h("div", { class: "space-y-1" },
      h("p", { class: "text-[13px] font-medium text-muted-foreground", text: T(title) }),
      h("ul", { class: "list-disc space-y-0.5 pl-5 text-sm" }, lines.map((line) => h("li", { class: "break-words", text: line })))));
  };
  list("What I tested", report.tested || []);
  list("What I observed", report.observed || []);
  box.append(h("div", { class: "flex gap-2.5 rounded-lg border px-3.5 py-2.5 text-sm" + (report.works ? "" : " border-destructive/30") },
    icon(report.works ? "circle-check" : "circle-x", "mt-[3px] " + (report.works ? "text-foreground" : "text-destructive")),
    h("div", { class: "min-w-0" },
      h("p", { class: "font-medium", text: report.works ? T("Conclusion · it works") : T("Conclusion · it does not work") }),
      report.diagnosis ? h("p", { class: "whitespace-pre-wrap break-words text-[13px] text-muted-foreground", text: report.diagnosis }) : null)));
  const steps = st.steps || [];
  const shots = steps.filter((s) => s.shot);
  if (shots.length) {
    const src = (n) => "/harness/missions/" + S.mid + "/screenshot?attempt=" + v.attempt + "&view=shot-" + n;
    box.append(h("div", { class: "grid grid-cols-2 gap-3" }, shots.slice(0, 6).map((s) => {
      const used = steps.some((x) => x.n < s.n && /^(browser_(click|keys|type)|gamepad_input)$/.test(x.tool));
      const caption = T("Capture ") + s.shot + " · " + (used ? T("after the controls") : T("as it opened"));
      return h("figure", { class: "min-w-0" },
        h("figcaption", { class: "mb-2 truncate text-[13px] text-muted-foreground", text: caption }),
        h("a", { href: src(s.shot), target: "_blank", rel: "noopener" },
          h("img", { src: src(s.shot), class: "aspect-video w-full rounded-lg border", alt: caption })));
    })));
  }
  if (steps.length) box.append(h("p", { class: "text-xs text-muted-foreground", text: plural(steps.length, T("recorded action"), T("recorded actions")) + (st.blocked && st.blocked.length ? " · " + T("evidence requested ") + st.blocked.length + "×" : "") }));
  return box;
}

function deliverySummary(m, host, files) {
  const last = S.events.findLast(e => e.kind === "task_end" && !e.data.stopped);
  const report = m.delivery;
  const section = (title, text) => {
    const part = h("section", { class: "space-y-1.5" },
      h("h4", { class: "text-sm font-semibold", text: T(title) }));
    if (text) part.append(h("p", { class: "whitespace-pre-wrap text-sm break-words", text }));
    host.append(part);
    return part;
  };
  host.replaceChildren();
  const summary = last?.data.summary;
  section("What was built", report?.built || (summary && summary !== "done" ? summary : m.plan?.goal));
  const entry = webEntry(files, m.plan?.entry_point);
  const usage = section("How to use", report?.usage);
  if (entry) {
    const url = "http://127.0.0.1:8080/" + entry.split("/").map(encodeURIComponent).join("/");
    usage.append(h("p", { class: "text-sm text-muted-foreground", text: T("Select Test below, or run this in the mission folder and open the local address.") }),
      h("code", { class: "path block select-all", text: "python -m http.server 8080 --bind 127.0.0.1" }),
      h("code", { class: "path block select-all", text: url }),
      h("p", { class: "text-xs text-muted-foreground", text: T("Stop the server with Ctrl+C.") }));
  } else if (!report?.usage) {
    usage.append(h("p", { class: "text-sm", text: T("Choose a file below or open the mission folder.") }));
  }
  if (report?.notes) section("Notes and limitations", report.notes);
  const checked = S.events.findLast(e => e.kind === "validation")?.data.selftest?.report;
  if (checked) {
    const how = section("How it was verified");
    const line = (label, items) => items.length && how.append(h("p", { class: "text-sm break-words" },
      h("span", { class: "font-medium", text: T(label) + ": " }), items.join("; ")));
    line("Tested", checked.tested || []);
    line("Observed", checked.observed || []);
    line("Conclusion", [checked.works ? T("it works") : T("it does not work")]);
  }
}
function webEntry(files, preferred) {
  if (preferred && /\.html?$/i.test(preferred) && files.includes(preferred)) return preferred;
  return files.filter(f => /\.html?$/i.test(f)).sort((a, b) =>
    Number(!/(^|\/)index\.html$/i.test(a)) - Number(!/(^|\/)index\.html$/i.test(b))
    || a.split("/").length - b.split("/").length)[0];
}

function finalCard(m) {
  const done = m.phase === "done", failed = m.phase === "failed";
  const ic = done ? "circle-check" : failed ? "circle-x" : "ban";
  const title = done ? T("Mission completed") : failed ? T("Mission failed") : T("Mission cancelled");
  const t = m.totals || {};
  const card = h("div", { class: "chat-card" }, cardHead(ic, title, null, fmt(t.seconds) + " · " + num(t.tokens) + " tokens"));
  const body = h("div", { class: "chat-card-body space-y-4" });
  const delivery = h("div", { class: "space-y-4 border-b pb-4" });
  if (done) body.append(delivery);
  if (m.error) body.append(h("div", { class: "flex gap-2.5 rounded-lg border border-destructive/30 px-3.5 py-2.5 text-sm" },
    icon("circle-alert", "mt-[3px] text-destructive"), h("p", { class: "min-w-0 break-words", text: serverMessage(m.error) })));
  else if (!done && !failed) body.append(h("p", { class: "text-sm text-muted-foreground", text: T("You stopped this mission. Existing files remain in the folder.") }));

  const files = h("div", { class: "flex flex-wrap gap-1.5" }, h("span", { class: "text-[13px] text-muted-foreground", text: T("Loading files…") }));
  const preview = h("div");
  loadFiles(m, files, preview, delivery);
  const launch = h("button", { class: "btn btn-outline btn-sm", type: "button" },
    icon("folder-open"), T("Open folder"));
  const launchError = h("p", { class: "error", role: "alert" });
  launch.onclick = async () => {
    launch.disabled = true; launchError.textContent = "";
    try { await api("/missions/" + m.id + "/open-folder", "POST"); }
    catch (e) { launchError.textContent = e.message; }
    finally { launch.disabled = false; }
  };
  const copy = h("button", { class: "btn btn-ghost btn-sm shrink-0", type: "button" }, icon("copy"), h("span", { text: T("Copy") }));
  copy.onclick = async () => {
    const label = copy.querySelector("span");
    try { await navigator.clipboard.writeText(m.workspace); label.textContent = T("Copied"); } catch { label.textContent = T("Select and copy"); }
    setTimeout(() => { label.textContent = T("Copy"); }, 1800);
  };
  body.append(
    h("div", { class: "space-y-2" }, h("p", { class: "text-[13px] font-medium text-muted-foreground", text: T("Files") }), files, preview),
    h("div", { class: "space-y-1.5" }, h("p", { class: "text-[13px] font-medium text-muted-foreground", text: T("Mission folder") }),
      h("code", { class: "path block", text: m.workspace }),
      h("div", { class: "flex flex-wrap gap-1" }, launch, copy), launchError),
    h("p", { class: "text-[12px] text-muted-foreground", text: T("Model · ") + fmt(t.seconds) + T(" of work · ") + num(t.tokens) + " tokens · " + plural(t.calls || 0, T("call"), T("calls")) }));
  const again = h("button", { class: "btn btn-outline btn-sm", type: "button" }, icon("message-square-plus"), h("span", { text: T("New mission") }));
  again.onclick = () => newMission();
  const elsewhere = h("button", { type: "button", class: "btn btn-ghost btn-sm" },
    icon("folder"), T("New mission in another folder"));
  elsewhere.onclick = (event) => { event.stopPropagation(); newMission(); togglePop("folderPop", true); };
  card.append(body, h("div", { class: "chat-card-foot" }, again, elsewhere));
  return agent(card);
}
async function loadFiles(m, box, preview, delivery) {
  const mid = m.id;
  const scroller = $("scroller");
  try {
    const list = S.files[mid] || (S.files[mid] = (await api("/missions/" + mid + "/files")).files);
    const stick = scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 80;
    if (m.phase === "done") deliverySummary(m, delivery, list);
    box.replaceChildren();
    if (!list.length) { box.append(h("span", { class: "text-[13px] text-muted-foreground", text: T("This folder is empty.") })); return; }
    const displayable = list.filter(f => /\.(html?|png|jpe?g|webp|gif|avif)$/i.test(f));
    const first = webEntry(displayable, m.plan?.entry_point) || displayable[0];
    const key = first && m.approved_hash ? (await api("/missions/" + mid + "/preview-key")).key : null;
    if (key) previewFile(mid, key, first, preview);
    for (const f of list) {
      const b = h("button", { class: "btn btn-outline btn-sm max-w-full", type: "button", title: T("Open ") + f }, icon("file-text"), h("span", { class: "truncate font-mono text-[12px]", text: f }));
      b.onclick = () => key && displayable.includes(f) ? previewFile(mid, key, f, preview) : openFile(mid, f);
      box.append(b);
    }
    if (stick && box.isConnected) scroller.scrollTop = scroller.scrollHeight;
  } catch (e) { box.replaceChildren(h("span", { class: "text-[13px] text-muted-foreground", text: e.message })); }
}
async function openFile(mid, name) {
  $("fileTitle").textContent = name; $("fileBody").textContent = T("Loading…"); $("fileDialog").showModal();
  try { $("fileBody").textContent = await api("/missions/" + mid + "/files/" + name.split("/").map(encodeURIComponent).join("/"), "GET", undefined, true); }
  catch (e) { $("fileBody").textContent = e.message; }
}
$("closeFile").onclick = () => $("fileDialog").close();
$("fileDialog").addEventListener("click", (e) => { if (e.target === $("fileDialog")) $("fileDialog").close(); });

function tail(m, thought) {
  const a = m.activity;
  const text = a ? activityText(m) : m.queued ? T("Queued while another mission uses the model") : T("Resuming…");
  return agent(
    thought.length ? thoughts(thought.slice(-1), true) : null,
    h("div", { class: "flex items-center gap-2.5 text-sm text-muted-foreground" },
      h("span", { class: "dots inline-flex gap-1", "aria-hidden": "true" }, h("span"), h("span"), h("span")),
      h("span", { text })));
}

// ---- the conversation, from the mission and its events -----------------------------------------
function items(m, events) {
  const out = [];
  const add = (key, sig, build) => out.push({ key, sig, build });
  const running = !!(m.totals && m.totals.running);
  let pending = [], group = null, sawScope = false, sawPlan = false, legacyDone = false;
  const lastScope = events.map((e) => e.kind).lastIndexOf("scope");
  const lastValidation = events.map(e => e.kind).lastIndexOf("validation");
  const lastPlan = events.map((e) => e.kind).lastIndexOf("plan");
  const take = () => { const t = pending; pending = []; return t; };
  const flush = () => {
    if (!group) return;
    const g = group; group = null;
    const active = running && !g.interrupted;
    add(g.key, [g.entries.length, !!g.end, active, S.open[g.key]].join("|"), () => taskGroup(g, active));
  };
  // Missions started before these events existed: show their scope and plan from the record.
  const legacy = () => {
    if (legacyDone) return; legacyDone = true;
    if (!sawScope && m.scope_summary) add("scope-legacy", "1", () => scopeMessage(m.scope_summary, m.assumptions, [], false));
    if (!sawPlan && m.plan) add("plan-" + m.plan_hash, [m.phase, m.approved_hash, S.revising].join("|"), () => planCard(m, []));
  };

  add("user", m.id, () => h("div", { class: "flex flex-col items-end gap-1.5" },
    h("div", { class: "msg-user", text: m.text }), missionMeta(m)));

  events.forEach((e, i) => {
    const d = e.data || {};
    switch (e.kind) {
      case "scope": {
        sawScope = true;
        const asking = (d.questions || []).length > 0, t = take();
        add("scope-" + e.n, "1", () => scopeMessage(d.summary, d.assumptions, t, asking));
        if (asking) {
          const live = i === lastScope && m.phase === "clarifying";
          add("q-" + e.n, live ? "live" : "done", () => questionCard(d.questions, live));
        }
        break;
      }
      case "answers": add("a-" + e.n, "1", () => answersBubble(d.pairs || [])); break;
      case "revision": add("rev-" + e.n, "1", () => user(h("p", { text: d.feedback }))); break;
      case "retry":
        add("r-" + e.n, "1", () => note("rotate-ccw", T("The model returned an invalid ") + T(d.what === "plano" ? "plan" : "scope") + T(". Retrying with feedback.")));
        break;
      case "plan": {
        sawPlan = true;
        const t = take();
        if (i === lastPlan && m.plan && d.hash === m.plan_hash) {
          add("plan-" + d.hash, [m.phase, m.approved_hash, m.pending?.id, S.revising].join("|"), () => planCard(m, t));
        } else {
          add("plan-old-" + e.n, "1", () => note("list-checks", T("Previous plan (") + plural(d.tasks || 0, T("task"), T("tasks")) + T("), superseded by the revision.")));
        }
        break;
      }
      case "approved": legacy(); add("ok-" + e.n, "1", () => note("check", T("Plan approved. Starting execution."))); break;
      case "task_start":
        legacy(); flush();
        group = { key: "t-" + e.n, kind: "task", task: d.task, title: d.title, total: m.plan ? m.plan.tasks.length : 0, entries: [], end: null };
        break;
      case "entry_contract":
        flush();
        if (d.found.length) add("entry-" + e.n, "1", () => note("file-text",
          T("Expected ") + d.expected + T(" · found ") + d.found.join(", ") + (d.fixed ? T(" · name corrected") : "")));
        break;
      case "resumed":
        flush(); add("resume-" + e.n, "1", () => note("rotate-ccw", T("Mission resumed")));
        break;
      case "paused": if (group) group.interrupted = true; flush(); break;
      case "repair_start":
        legacy(); flush();
        group = { key: "fix-" + e.n, kind: "repair", ...d, entries: [], end: null };
        break;
      case "selftest_start":
        legacy(); flush();
        group = { key: "st-" + e.n, kind: "selftest", attempt: d.attempt, entries: [], end: null };
        break;
      case "selftest_blocked":
        if (group) group.entries.push({ type: "gaps", gaps: d.gaps || [] });
        break;
      case "tool":
        if (!group) group = { key: "t-" + e.n, kind: "task", task: "", title: T("Actions"), entries: [], end: null };
        group.entries.push({ type: "tool", d });
        break;
      case "thinking":
        if (group) group.entries.push({ type: "thinking", text: d.text }); else pending.push(d.text);
        break;
      case "task_end":
        if (group) { group.end = d; flush(); }
        break;
      case "validation": {
        legacy(); flush();
        const last = (TERMINAL.includes(m.phase) || m.phase === "paused") && i === lastValidation;
        add("v-" + e.n, String(last), () => validationCard(d, last));
        break;
      }
      case "recovered": add("rec-" + e.n, "1", () => note("rotate-ccw", T("My Harness restarted. This mission was interrupted and can continue from the saved point."))); break;
      default: break; // phase changes, errors (in the final card), ignored redeliveries
    }
  });
  legacy();
  const working = !!(group && !group.end && running);
  flush();
  if (m.phase === "clarifying" && lastScope < 0 && m.questions.length) add("q-legacy", "live", () => questionCard(m.questions, true));
  if (m.phase === "paused") {
    add("pause-" + m.pause_id, m.pause_id, () => pauseCard(m));
  } else if (TERMINAL.includes(m.phase)) {
    add("final", [m.phase, m.error, m.totals.tokens].join("|"), () => finalCard(m));
  } else if (WORKING.includes(m.phase) && !working) {
    const t = pending.slice();
    add("tail", [m.activity ? m.activity.doing : "", m.queued, t.length].join("|"), () => tail(m, t));
  }
  return out;
}

function reconcile(host, list) {
  const keep = new Set(list.map((x) => x.key));
  for (const node of [...host.children]) if (!keep.has(node.dataset.key)) { S.nodes.delete(node.dataset.key); node.remove(); }
  let prev = null;
  for (const it of list) {
    const sig = String(it.sig);
    let node = S.nodes.get(it.key);
    if (!node || node.dataset.sig !== sig) {
      const fresh = it.build();
      fresh.dataset.key = it.key; fresh.dataset.sig = sig;
      if (node && node.parentNode === host) node.replaceWith(fresh);
      node = fresh; S.nodes.set(it.key, node);
    }
    const want = prev ? prev.nextSibling : host.firstChild;
    if (want !== node) host.insertBefore(node, want);
    prev = node;
  }
}

function activityText(m) {
  const doing = m.activity?.doing || "";
  const task = doing.match(/^Executando a tarefa (\d+) de (\d+): ([\s\S]*)/);
  if (task) return T("Task ") + task[1] + T(" of ") + task[2] + " · " + task[3];
  if (m.phase === "validating" && doing.startsWith("Conferindo")) return T("Validation · attempt ") + m.attempt;
  if (doing.startsWith("Autoteste")) return T("Self-test · attempt ") + m.attempt;
  if (doing.startsWith("Corrigindo") && m.repair) return T("Repair · attempt ") + m.repair.attempt;
  if (doing.startsWith("Corrigindo")) return T("Correcting failed checks");
  if (doing.startsWith("O rascunho")) return T("Retrying with feedback");
  if (doing.startsWith("Preparando o resumo")) return T("Writing the summary");
  if (doing.startsWith("Finalizando")) return T("Finishing validation");
  if (doing.startsWith("Preparando")) return T("Preparing workspace");
  if (doing.startsWith("Refazendo")) return T("Revising plan");
  if (doing.startsWith("Relendo")) return T("Reviewing answers");
  return PHASE[m.phase];
}

// The plan is a living document. The original plan stays above, finished and collapsible. Each
// time validation rejects the work the harness writes a correction plan from the failed
// criteria; the newest one is the active plan, with live step states, and earlier ones stay as
// history.
function stepRow(symbol, title, state, current, hint) {
  return h("li", { "aria-current": current ? "step" : null, title: hint || null },
    symbol, h("span", { class: "min-w-0 flex-1 break-words", text: title }),
    h("span", { class: "text-xs", text: T(state) }));
}
const STEP_STATE = { done: "Done", current: "Current", pending: "Pending", stopped: "Stopped" };
function planSection(key, head, open, rows) {
  const d = S.sections[key] ??= {};
  const el = h("details", { class: "plan-part" });
  el.append(h("summary", {}, h("span", { class: "min-w-0 flex-1 truncate", text: head[0] }), h("span", { class: "meta shrink-0", text: head[1] })),
    h("ol", {}, rows));
  el.open = d.open ?? open;
  el.querySelector("summary").onclick = () => { d.open = !el.open; };
  return el;
}

function renderOverview(m) {
  const box = $("overview");
  box.hidden = !m?.plan || !["executing", "validating", "paused"].includes(m.phase);
  if (box.hidden) { box.dataset.id = ""; return; }
  const progress = $("repairProgress");
  progress.hidden = true;
  const states = new Map();
  for (const {kind, data} of S.events) {
    if (kind === "approved") states.clear();
    if (kind === "task_start") states.set(data.task, "Current");
    if (kind === "task_end" && data.task) states.set(data.task, data.stopped ? "Stopped" : "Done");
  }
  const tasks = m.plan.tasks, plans = m.corrections || [];
  const doneTasks = Math.max(m.completed_tasks, tasks.filter(t => states.get(t.id) === "Done").length);
  const sig = JSON.stringify([locale, m.id, m.phase, doneTasks, ...states, plans]);
  if (box.dataset.id === m.id && box.dataset.sig === sig) return;
  if (box.dataset.id !== m.id) { box.querySelector("details").open = true; S.sections = {}; }
  box.dataset.id = m.id; box.dataset.sig = sig;
  const active = plans.length && plans[plans.length - 1].result === "running" ? plans[plans.length - 1] : null;
  const stepsDone = active ? active.steps.filter(s => s.state === "done").length : 0;
  $("progress").textContent = active
    ? T("Correction plan ") + active.n + " · " + stepsDone + " / " + active.steps.length
    : doneTasks + " / " + tasks.length;
  const host = $("steps");
  const sections = [];
  const original = tasks.map(task => {
    const state = doneTasks >= task.id ? "Done" : (states.get(task.id) || "Pending");
    const current = state === "Current" && !plans.length && m.phase !== "paused";
    const symbol = state === "Done" ? icon("circle-check") : current ? spinner() :
      h("span", { class: "grid size-4 place-items-center font-mono text-xs", text: task.id });
    return stepRow(symbol, task.title, state, current);
  });
  // Until the first correction the original plan is the active one; afterwards it is history.
  sections.push(planSection("original", [T("Original plan"), doneTasks + " / " + tasks.length], !plans.length, original));
  plans.forEach((cp, i) => {
    const latest = i === plans.length - 1, live = latest && cp.result === "running";
    const rows = cp.steps.map(step => {
      const current = live && step.state === "current" && m.phase !== "paused";
      const symbol = step.state === "done" ? icon("circle-check") : current ? spinner() :
        h("span", { class: "grid size-4 place-items-center font-mono text-xs", text: step.id });
      return stepRow(symbol, T("Repair · attempt ") + step.attempt + " — " + T(step.description), STEP_STATE[step.state], current,
        strategyName(step.strategy));
    });
    const result = cp.result === "passed" ? T("Passed") : cp.result === "failed" ? T("Failed checks") : T("In progress");
    sections.push(planSection("fix-" + cp.n, [T("Correction plan ") + cp.n + " · " + plural(cp.steps.length, T("step"), T("steps")), result], live, rows));
  });
  host.replaceChildren(...sections);
  const current = host.querySelector("[aria-current]");
  if (current) { const list = current.parentElement; list.scrollTop = current.offsetTop - (list.clientHeight - current.clientHeight) / 2; }
}

function confirmRemoval(m) {
  const dialog = $("deleteDialog"), confirm = $("confirmDelete");
  $("deleteTopic").textContent = m.text;
  $("deleteError").textContent = "";
  $("keep").onclick = () => dialog.close();
  confirm.onclick = async () => {
    confirm.disabled = true;
    try {
      await api("/missions/" + m.id, "DELETE");
      delete S.files[m.id];
      if (S.mid === m.id) newMission();
      dialog.close(); loadList(); pollNotes();
    } catch (e) { $("deleteError").textContent = e.message; }
    finally { confirm.disabled = false; }
  };
  dialog.showModal();
}

function previewFile(mid, key, name, host) {
  const src = "/harness/missions/" + mid + "/preview/" + key + "/" + name.split("/").map(encodeURIComponent).join("/");
  const html = /\.html?$/i.test(name);
  const media = html ? h("iframe", { src, sandbox: "allow-scripts", title: name,
    referrerpolicy: "no-referrer", class: "w-full aspect-video rounded-lg border bg-white" })
    : h("img", { src, alt: name, class: "max-h-80 mx-auto rounded-lg object-contain" });
  const source = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: T("View source"),
    onclick: () => openFile(mid, name) });
  const expand = h("button", { class: "btn btn-outline btn-sm", type: "button", text: html ? T("Test") : T("Expand"),
    onclick: () => {
      const dialog = $("artifactDialog");
      $("artifactTitle").textContent = name;
      $("largePreview").replaceChildren(media);
      dialog.onclose = () => host.prepend(media);
      dialog.showModal();
    } });
  host.replaceChildren(media, h("div", { class: "mt-2 flex items-center gap-1" },
    h("span", { class: "mr-auto truncate font-mono text-xs text-muted-foreground", text: name }),
    html && source, expand));
}

// The mission folder is shown in every state, from the first moment to the last, so the work done
// so far can always be inspected.
function renderFolderBar(m) {
  const bar = $("folderBar");
  bar.hidden = !m || !m.workspace;
  if (bar.hidden) return;
  $("folderPath").textContent = m.workspace;
  $("folderPath").title = T("Mission folder");
  bar.dataset.id = m.id;
}
$("folderOpen").onclick = async () => {
  const m = S.mission; if (!m) return;
  $("folderOpen").disabled = true; $("folderErr").textContent = "";
  try { await api("/missions/" + m.id + "/open-folder", "POST"); }
  catch (e) { $("folderErr").textContent = e.message; }
  finally { $("folderOpen").disabled = false; }
};
$("folderCopy").onclick = async () => {
  const m = S.mission, label = $("folderCopy").querySelector("span"); if (!m) return;
  try { await navigator.clipboard.writeText(m.workspace); label.textContent = T("Copied"); } catch { label.textContent = T("Select and copy"); }
  setTimeout(() => { label.textContent = T("Copy"); }, 1800);
};

function render() {
  const m = S.mission, thread = $("thread"), scroller = $("scroller");
  renderFolderBar(m);
  const stick = !thread.childElementCount || scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 80;
  renderOverview(m);
  $("welcome").hidden = !!m; thread.hidden = !m;
  $("title").textContent = m ? m.text.split("\n")[0] : T("New mission");
  document.title = m ? m.text.split("\n")[0].slice(0, 60) + " · My Harness" : "My Harness";
  const pb = $("phaseBadge"); pb.hidden = !m;
  if (m) { pb.textContent = PHASE[m.phase] || m.phase; pb.className = "badge max-sm:hidden" + (["clarifying", "awaiting_approval"].includes(m.phase) ? " badge-solid" : ""); }
  if (m) {
    reconcile(thread, items(m, S.events));

  } else {
    thread.replaceChildren(); S.nodes.clear();
  }
  renderStatus(); refreshComposer(); markList();
  if (m && stick) scroller.scrollTop = scroller.scrollHeight;
}

// ---- status line: running or stopped, what now, live time and tokens --------------------------
function renderStatus() {
  const m = S.mission, st = $("status");
  const preview = m?.activity?.thinking || "";
  $("preview").hidden = !preview;
  if ($("previewText").textContent !== preview) $("previewText").textContent = preview;
  $("thinkingTime").hidden = true;
  st.hidden = !m; if (!m) return;
  const a = m.activity, sIcon = $("statusIcon");
  let ic, doing, detail = "";
  if (a) {
    ic = spinner("size-4"); doing = activityText(m); detail = (a.detail || "").replace(/^usou /, T("Used "));
  } else if (m.phase === "clarifying") { ic = icon("circle-pause", "size-4"); doing = T("Paused for your answers"); }
  else if (m.phase === "awaiting_approval") { ic = icon("circle-pause", "size-4"); doing = T("Paused for plan approval"); }
  else if (m.phase === "paused") { ic = icon("circle-pause", "size-4"); doing = T("Mission paused"); }
  else if (m.phase === "done") { ic = icon("circle-check", "size-4"); doing = T("Completed"); }
  else if (m.phase === "failed") { ic = icon("circle-x", "size-4 text-destructive"); doing = T("Stopped before completion"); }
  else if (m.phase === "cancelled") { ic = icon("ban", "size-4"); doing = T("Cancelled"); }
  else { ic = icon("hourglass", "size-4"); doing = m.queued ? T("Queued while another mission uses the model") : T("Resuming…"); }
  sIcon.replaceChildren(ic);
  $("statusDoing").textContent = doing;
  $("statusDetail").dataset.base = detail;
  S.clock = { at: performance.now(), totals: m.totals || {}, model: a ? a.model_seconds : null };
  tick();
}
function tick() {
  const c = S.clock; if (!c || $("status").hidden) return;
  const live = c.totals.running ? (performance.now() - c.at) / 1000 : 0;
  $("countTime").textContent = fmt((c.totals.seconds || 0) + live);
  $("countTokens").textContent = num(c.totals.tokens) + " tokens";
  $("countCalls").textContent = plural(c.totals.calls || 0, T("call"), T("calls"));
  const parts = [];
  $("thinkingTime").hidden = c.model == null;
  if (c.model != null) $("thinkingTime").textContent = T("Thinking") + " · " + fmt(c.model + live) + " ·";
  if ($("statusDetail").dataset.base) parts.push($("statusDetail").dataset.base);
  $("statusDetail").textContent = parts.length ? " · " + parts.join(" · ") : "";
  $("status").title = $("statusDoing").textContent + $("statusDetail").textContent;
}
setInterval(tick, 1000);

// ---- missions: open, list, poll ------------------------------------------------------------
function openMission(id) {
  clearTimeout(S.timer);
  S.mid = id; S.mission = null; S.events = []; S.after = 0; S.nodes.clear(); S.open = {}; S.revising = false;
  $("thread").replaceChildren();
  $("preview").open = false;
  $("overview").hidden = $("preview").hidden = $("status").hidden = $("folderBar").hidden = true;
  $("send").disabled = true;
  history.replaceState(null, "", "?mission=" + encodeURIComponent(id));
  closeSide();
  poll();
}
function newMission() {
  clearTimeout(S.timer);
  S.mid = null; S.mission = null; S.events = []; S.after = 0; S.revising = false;
  history.replaceState(null, "", "/");
  if (S.cfg) resetPickers();
  closeSide(); render(); $("input").focus();
}
$("newMission").onclick = newMission;

let pollVersion = 0;
async function poll() {
  clearTimeout(S.timer);
  const mid = S.mid, request = ++pollVersion; if (!mid) return;
  try {
    const m = await api("/missions/" + encodeURIComponent(mid));
    const ev = await api("/missions/" + encodeURIComponent(mid) + "/events?after=" + S.after);
    if (request !== pollVersion || mid !== S.mid) return; // another mission was opened meanwhile
    S.events.push(...ev.events); S.after = ev.next;
    const changed = !S.mission || S.mission.phase !== m.phase;
    S.mission = m;
    if (m.phase === "awaiting_approval" || m.phase === "clarifying") { /* keep S.revising */ } else S.revising = false;
    render();
    if (changed) loadList();
  } catch (e) {
    if (request !== pollVersion || mid !== S.mid) return;
    if (!S.mission) { newMission(); toast(e.message); return; }
  }
  const m = S.mission;
  if (m && !TERMINAL.includes(m.phase)) S.timer = setTimeout(poll, m.activity || WORKING.includes(m.phase) ? 1000 : 3000);
}

const LIST_ICON = { paused: "circle-pause", done: "circle-check", failed: "circle-x", cancelled: "ban", clarifying: "circle-pause", awaiting_approval: "circle-pause" };
async function loadList() {
  try {
    const list = (await api("/missions")).slice(0, 30), box = $("missionList");
    box.replaceChildren();
    if (!list.length) box.append(h("p", { class: "px-2.5 py-2 text-[13px] text-muted-foreground", text: T("No missions yet.") }));
    for (const m of list) {
      const ic = LIST_ICON[m.phase];
      const b = h("button", { class: "side-item min-w-0 flex-1", type: "button", "data-id": m.id, title: (PHASE[m.phase] || m.phase) + ": " + m.text },
        ic ? icon(ic, "size-3.5 text-muted-foreground" + (m.phase === "failed" ? " text-destructive" : "")) : spinner("size-3.5 text-muted-foreground"),
        h("span", { class: "min-w-0 flex-1 truncate", text: m.text }));
      b.onclick = () => openMission(m.id);
      const active = WORKING.includes(m.phase);
      const remove = h("button", { class: "btn btn-ghost btn-icon text-muted-foreground", type: "button",
        title: active ? T("Stop before deleting") : T("Delete mission"),
        "aria-label": T("Delete mission") + " · " + m.text, disabled: active,
        onclick: () => confirmRemoval(m) }, icon("trash-2", "size-3.5"));
      box.append(h("div", { class: "flex items-center" }, b, remove));
    }
    markList();
  } catch { /* the list is a convenience */ }
}
function markList() {
  for (const b of $("missionList").querySelectorAll("[data-id]")) {
    if (b.dataset.id === S.mid) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  }
}

// ---- sidebar drawer (small screens) ---------------------------------------------------------
function openSide() { $("sidebar").dataset.open = "true"; $("scrim").hidden = false; $("openSide").setAttribute("aria-expanded", "true"); }
function closeSide() { $("sidebar").dataset.open = "false"; $("scrim").hidden = true; $("openSide").setAttribute("aria-expanded", "false"); }
$("openSide").onclick = openSide; $("closeSide").onclick = closeSide; $("scrim").onclick = closeSide;

// ---- notifications --------------------------------------------------------------------------
let desktopOk = false;
function togglePanel(open) {
  const panel = $("notifPanel"), on = open === undefined ? panel.hidden : open;
  panel.hidden = !on; $("bell").setAttribute("aria-expanded", String(on));
}
$("bell").onclick = (e) => { e.stopPropagation(); togglePanel(); };
$("notifPanel").addEventListener("click", (e) => e.stopPropagation());
document.addEventListener("click", () => { togglePanel(false); togglePop("modelPop", false); togglePop("folderPop", false); });
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") { togglePanel(false); togglePop("modelPop", false); togglePop("folderPop", false); closeSide(); }
});
let noteTimer;
async function pollNotes() {
  try {
    const r = await api("/notifications?unseen=true&after=0");
    const box = $("notes"); box.replaceChildren();
    $("badge").textContent = r.messages.length; $("badge").hidden = !r.messages.length;
    if (!r.messages.length) box.append(h("p", { class: "py-4 text-sm text-muted-foreground", text: T("You’re all caught up.") }));
    for (const n of r.messages) {
      const topic = n.body.split("\n")[Number(n.body.startsWith("A execução foi interrompida por um reinício;"))];
      const open = h("button", { class: "btn btn-outline btn-sm", type: "button", text: T("Open") });
      open.onclick = async () => { await api("/notifications/" + n.id + "/seen", "POST"); togglePanel(false); openMission(n.mission_id); pollNotes(); };
      const dismiss = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: T("Dismiss") });
      dismiss.onclick = async () => { await api("/notifications/" + n.id + "/seen", "POST"); pollNotes(); };
      box.append(h("div", { class: "row" }, h("div", { class: "min-w-0 flex-1 space-y-1" },
        h("p", { class: "text-sm font-semibold", text: noticeTitle(n.kind) }),
        h("p", { class: "text-[13px] whitespace-pre-line text-muted-foreground", text: topic }),
        h("div", { class: "flex gap-2 pt-1" }, open, dismiss))));
      if (n.id > S.seen) { S.seen = n.id; if (desktopOk && document.hidden) new Notification(noticeTitle(n.kind), { body: topic }); }
    }
  } catch { /* the server is restarting: try again */ }
  clearTimeout(noteTimer); noteTimer = setTimeout(pollNotes, 4000);
  if (!S.mid || (S.mission && TERMINAL.includes(S.mission.phase))) loadList();
}
$("desktop").onclick = async () => {
  if (!("Notification" in window)) { $("desktopNote").textContent = T("Unsupported by this browser."); return; }
  desktopOk = (await Notification.requestPermission()) === "granted";
  $("desktopNote").textContent = desktopOk ? T("Enabled") : T("Permission denied");
};

// ---- settings: instructions, recurring missions, diagnostics ---------------------------------
const TABS = { tabInstr: "paneInstr", tabSched: "paneSched", tabGroq: "paneGroq", tabDiag: "paneDiag" };
function selectTab(which) {
  for (const [tab, pane] of Object.entries(TABS)) {
    $(tab).setAttribute("aria-selected", String(tab === which)); $(pane).hidden = tab !== which;
  }
}
for (const tab of Object.keys(TABS)) $(tab).onclick = () => selectTab(tab);
$("openSettings").onclick = () => { closeSide(); loadSettings(); $("settings").showModal(); };
$("closeSettings").onclick = () => $("settings").close();
$("settings").addEventListener("click", (e) => { if (e.target === $("settings")) $("settings").close(); });

async function loadSettings(readInstructions = true) {
  const c = choice();
  $("schedWith").textContent = T("Uses the model selected in the message box · ") + modelText(c.backend, c.model) +
    T(" · effort ") + EFFORTS[c.effort].toLowerCase() + T(". Allow at least ") + S.cfg.min_schedule_minutes + T(" min between runs.");
  renderDiag();
  if (typeof renderGroqKey === "function") renderGroqKey(); // groq.js loads right after this file
  try {
    if (readInstructions) $("instructions").value = (await api("/memory")).instructions;
    const list = await api("/schedules"), box = $("schedules"); box.replaceChildren();
    if (!list.length) box.append(h("p", { class: "py-2 text-sm text-muted-foreground", text: T("No recurring missions.") }));
    for (const s of list) {
      const cancel = h("button", { class: "btn btn-destructive btn-sm", type: "button" }, icon("trash-2"), h("span", { text: T("Cancel") }));
      cancel.onclick = async () => { await api("/schedules/" + s.id, "DELETE"); loadSettings(false); };
      box.append(h("div", { class: "row items-center" }, h("div", { class: "min-w-0 flex-1" },
        h("p", { class: "truncate text-sm font-medium", text: s.mission }),
        h("p", { class: "text-[13px] text-muted-foreground", text: T("every ") + Math.round(s.every_seconds / 60) + T(" min · next run ") + new Date(s.next_due * 1000).toLocaleString(locale) })), cancel));
    }
  } catch (e) { $("schedErr").textContent = e.message; }
}
function renderDiag() {
  const c = S.cfg, box = $("diag"); box.replaceChildren();
  const rows = [
    [T("Default server"), BACKENDS[c.backend]], [T("Default Ollama model"), c.ollama_model], [T("Default LM Studio model"), c.lmstudio_model], [T("Default Groq model"), c.groq_model],
    [T("Default effort"), EFFORTS[c.effort]], [T("State storage"), c.state === "postgres" ? "PostgreSQL" : "SQLite"],
    [T("Worker"), c.worker ? T("active in this process") : T("in another process")],
    [T("Allowed commands"), c.commands.length ? c.commands.join(", ") : T("none")],
    [T("Issue tool"), c.issues ? T("enabled") : T("disabled")],
    [T("Notifications for"), c.notify.map(noticeTitle).join(", ") || T("nothing")],
    [T("Mission folders"), S.base.base], [T("Default folder"), S.base.default],
  ];
  for (const [k, v] of rows) box.append(h("dt", { class: "text-muted-foreground", text: k }), h("dd", { class: "font-mono text-[12.5px] break-all", text: String(v || "—") }));
}
$("saveInstr").onclick = async () => {
  try { await api("/memory/instructions", "PUT", { text: $("instructions").value }); $("instrNote").textContent = T("Saved."); }
  catch (e) { $("instrNote").textContent = e.message; }
};
$("addSched").onclick = async () => {
  $("schedErr").textContent = "";
  try {
    await api("/schedules", "POST", { mission: $("schedMission").value, every_minutes: parseInt($("schedEvery").value, 10) || 0, ...choice() });
    $("schedMission").value = ""; loadSettings(false);
  } catch (e) { $("schedErr").textContent = e.message; }
};

$("closeArtifact").onclick = () => $("artifactDialog").close();
$("language").onchange = () => {
  locale = $("language").value;
  try { localStorage.setItem("harness-language", locale); } catch {}
  const answers = [...$("thread").querySelectorAll("fieldset input")].map(el => [el.value, el.checked]);
  const backend = chosen("backend"), effort = chosen("effort"), base = $("base").value;
  translatePage(); labels();
  radios($("backend"), "backend", BACKENDS, backend, pickBackend);
  radios($("effort"), "effort", EFFORTS, effort, refreshComposer);
  setBase(S.base); $("base").value = base;
  for (const id of ["instrNote", "schedErr", "desktopNote"]) $(id).textContent = "";
  for (const node of S.nodes.values()) node.dataset.sig = "";
  render();
  $("thread").querySelectorAll("fieldset input").forEach((el, i) => {
    if (answers[i]) [el.value, el.checked] = answers[i];
  });
  loadSettings(false); loadModels(); loadList(); pollNotes();
};

// ---- start ------------------------------------------------------------------------------------
$("theme").onclick = () => window.harnessTheme.toggle();
async function init() {
  const cfg = S.cfg = await api("/config");
  resetPickers();
  setBase(cfg.workspace);
  const open = new URLSearchParams(location.search).get("mission");
  if (open) openMission(open); else render();
  loadList();
}
init().then(pollNotes).catch((e) => toast(e.message));

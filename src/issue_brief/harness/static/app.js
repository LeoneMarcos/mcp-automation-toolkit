// Harness UI. Plain browser JavaScript, no build step. Everything the model or the server sends is
// put on the page with textContent, never as HTML.
"use strict";

const TOKEN = document.querySelector('meta[name="harness-token"]').content;
const $ = (id) => document.getElementById(id);
const S = { mid: null, after: 0, timer: null, planKey: "", questionKey: "", pending: null, base: null };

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
  for (const kid of kids.flat()) if (kid !== undefined && kid !== null) e.append(kid);
  return e;
}
function icon(name, cls) {
  const NS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("class", "icon" + (cls ? " " + cls : ""));
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(NS, "use");
  use.setAttribute("href", "/static/icons.svg#" + name);
  svg.append(use);
  return svg;
}
const clear = (node) => node.replaceChildren();
const show = (node, on) => node.classList.toggle("hidden", !on);

async function api(path, method = "GET", body) {
  const r = await fetch("/harness" + path, {
    method,
    headers: { "content-type": "application/json", "x-harness-token": TOKEN },
    body: body ? JSON.stringify(body) : undefined,
  });
  const text = await r.text();
  let data = {};
  try { data = JSON.parse(text); } catch { data = text; }
  if (!r.ok) {
    const d = data && data.detail;
    throw new Error(d ? (typeof d === "string" ? d : JSON.stringify(d)) : r.statusText);
  }
  return data;
}

const fmt = (s) => { s = Math.max(0, Math.round(s)); return s < 60 ? s + "s" : Math.floor(s / 60) + "min " + String(s % 60).padStart(2, "0") + "s"; };
const num = (n) => Math.round(n).toLocaleString("pt-BR");

const LABEL = {
  scoping: "Avaliando o escopo", clarifying: "Aguardando suas respostas", planning: "Gerando o plano",
  awaiting_approval: "Aguardando sua aprovação", executing: "Executando", validating: "Validando o resultado",
  done: "Concluída", failed: "Falhou", cancelled: "Cancelada",
};
const TONE = {
  scoping: "badge-primary", planning: "badge-primary", executing: "badge-primary", validating: "badge-primary",
  clarifying: "badge-warning", awaiting_approval: "badge-warning", done: "badge-success",
  failed: "badge-destructive", cancelled: "",
};
const BACKENDS = { offline: "Offline (teste)", ollama: "Ollama", lmstudio: "LM Studio" };
const EFFORTS = { low: "Baixo", medium: "Médio", high: "Alto" };
const DONE = ["done", "failed", "cancelled"];

// ---- stage rail -------------------------------------------------------------------------------
const STAGES = [
  ["Escopo", "circle-help"], ["Plano", "list-checks"], ["Aprovação", "hand"],
  ["Execução", "terminal"], ["Validação", "shield-check"],
];
// Which stage a mission is in, and whether that stage is waiting on the person.
function stagePosition(m) {
  if (!m) return { index: -1, state: "current" };
  switch (m.phase) {
    case "scoping": return { index: 0, state: "current" };
    case "clarifying": return { index: 0, state: "waiting" };
    case "planning": return { index: 1, state: "current" };
    case "awaiting_approval": return { index: 2, state: "waiting" };
    case "executing": return { index: 3, state: "current" };
    case "validating": return { index: 4, state: "current" };
    case "done": return { index: 5, state: "done" };
    default: {
      const index = m.validations.length ? 4 : m.approved_hash ? 3 : m.plan ? 2 : m.clarification_rounds ? 1 : 0;
      return { index, state: m.phase === "failed" ? "failed" : "stopped" };
    }
  }
}
function renderRail(m) {
  const { index, state } = stagePosition(m);
  const rail = $("rail"); clear(rail);
  STAGES.forEach(([name, ic], i) => {
    const s = i < index ? "done" : i === index ? state : "todo";
    const dot = h("span", { class: "dot" }, icon(s === "done" ? "check" : s === "failed" ? "x" : ic));
    rail.append(h("li", { class: "stage", title: name, "data-state": s === "stopped" ? "todo" : s, "aria-current": s === "current" || s === "waiting" ? "step" : false },
      dot, h("span", { class: "name", text: name })));
  });
}

// ---- start screen -----------------------------------------------------------------------------
function radios(host, name, options, selected, onchange) {
  clear(host);
  for (const [value, label] of Object.entries(options)) {
    const input = h("input", { type: "radio", name, value, checked: value === selected });
    input.onchange = () => { if (onchange) onchange(value); updateSchedWith(); };
    host.append(h("label", {}, input, h("span", { text: label })));
  }
}
const chosen = (name) => document.querySelector("input[name=" + name + "]:checked").value;

async function init() {
  renderRail(null);
  $("theme").onclick = () => window.harnessTheme.toggle();
  const cfg = await api("/config");
  radios($("backend"), "backend", BACKENDS, cfg.backend, loadModels);
  radios($("effort"), "effort", EFFORTS, cfg.effort);
  $("engine").textContent = (cfg.worker ? "Worker ativo" : "Sem worker") + " · " + cfg.state;
  setBase(cfg.workspace);
  await loadModels();
  const open = new URLSearchParams(location.search).get("mission");
  if (open) { S.mid = open; poll(); } else { loadRecent(); }
  updateSchedWith();
}
async function loadModels() {
  const b = chosen("backend"); clear($("models")); $("backendNote").textContent = "";
  try {
    const r = await api("/models/" + b);
    for (const m of r.models) $("models").append(new Option(m));
    $("backendNote").textContent = r.error ? r.error : r.models.length + " modelo(s) disponível(is) neste backend.";
  } catch (e) { $("backendNote").textContent = e.message; }
}
async function loadRecent() {
  try {
    const list = (await api("/missions")).slice(0, 6);
    show($("recent"), list.length > 0);
    const box = $("recentList"); clear(box);
    for (const m of list) {
      const open = h("button", { class: "btn btn-ghost btn-sm ml-auto", type: "button", text: "Abrir" });
      open.onclick = () => openMission(m.id);
      box.append(h("div", { class: "row items-center" },
        h("span", { class: "badge " + (TONE[m.phase] || ""), text: LABEL[m.phase] || m.phase }),
        h("span", { class: "min-w-0 flex-1 truncate text-sm", text: m.text }), open));
    }
  } catch (e) { /* the list is a convenience */ }
}
function openMission(id) {
  S.mid = id; S.after = 0; S.planKey = ""; S.questionKey = "";
  clear($("log")); history.replaceState(null, "", "?mission=" + id); poll();
}

// ---- workspace base folder --------------------------------------------------------------------
function setBase(info) {
  S.base = info;
  $("base").value = info.base; $("base").removeAttribute("aria-invalid");
  $("baseKind").textContent = info.is_default ? "Padrão" : "Personalizada";
  $("baseKind").className = "badge " + (info.is_default ? "" : "badge-primary");
  show($("baseReset"), !info.is_default);
  $("baseHint").textContent = "Cada missão cria a própria pasta isolada em: " + info.layout.replace("<id>", "‹id›") +
    ". Cole o caminho completo; se a pasta não existir, ela é criada.";
  $("baseErr").textContent = "";
}
async function saveBase(path) {
  $("baseErr").textContent = ""; $("base").removeAttribute("aria-invalid");
  try { setBase(await api("/workspace", "PUT", { path })); return true; }
  catch (e) { $("baseErr").textContent = e.message; $("base").setAttribute("aria-invalid", "true"); return false; }
}
$("base").onchange = () => { if ($("base").value.trim() !== S.base.base) saveBase($("base").value); };
$("baseReset").onclick = () => saveBase(null);

$("go").onclick = async () => {
  $("startErr").textContent = "";
  if ($("base").value.trim() !== S.base.base && !(await saveBase($("base").value))) return;
  try {
    const m = await api("/missions", "POST", {
      mission: $("mission").value, backend: chosen("backend"), model: $("model").value, effort: chosen("effort"),
    });
    openMission(m.id);
  } catch (e) { $("startErr").textContent = e.message; }
};
$("again").onclick = () => { clearTimeout(S.timer); S.mid = null; history.replaceState(null, "", "/"); location.reload(); };
$("cancel").onclick = () => api("/missions/" + S.mid + "/cancel", "POST").catch((e) => showError(e.message));
$("copyPath").onclick = async () => {
  const label = $("copyPath").querySelector("span");
  try { await navigator.clipboard.writeText($("workspacePath").textContent); label.textContent = "Copiado"; }
  catch { label.textContent = "Selecione e copie"; }
  setTimeout(() => { label.textContent = "Copiar caminho"; }, 1800);
};
function showError(text) { $("error").textContent = text || ""; show($("errorBox"), !!text); }

// ---- questions, plan, approval ----------------------------------------------------------------
$("sendAnswers").onclick = async () => {
  const answers = {}; $("clarErr").textContent = "";
  for (const q of document.querySelectorAll("#questions [data-id]")) {
    const pick = q.querySelector("input[type=radio]:checked"), other = q.querySelector("input[type=text]");
    answers[q.dataset.id] = pick && pick.value !== "__other__" ? pick.value : other.value;
  }
  try { await api("/missions/" + S.mid + "/answers", "POST", { answers }); poll(); }
  catch (e) { $("clarErr").textContent = e.message; }
};
$("approve").onclick = async () => {
  $("planErr").textContent = "";
  try { await api("/missions/" + S.mid + "/approve", "POST", { call_id: S.pending.id, plan_hash: S.pending.plan_hash }); poll(); }
  catch (e) { $("planErr").textContent = e.message; }
};
$("revise").onclick = async () => {
  $("planErr").textContent = "";
  try { await api("/missions/" + S.mid + "/revise", "POST", { feedback: $("feedback").value }); $("feedback").value = ""; poll(); }
  catch (e) { $("planErr").textContent = e.message; }
};

function renderQuestions(m) {
  const key = "q" + m.clarification_rounds; if (key === S.questionKey) return; S.questionKey = key;
  const box = $("questions"); clear(box);
  for (const q of m.questions) {
    const group = h("fieldset", { class: "space-y-2", "data-id": q.id }, h("legend", { class: "mb-2 text-sm font-medium", text: q.text }));
    const other = h("input", { class: "field", type: "text", placeholder: q.options.length ? "Se escolheu “Outra resposta”" : "Sua resposta",
      "aria-label": "Resposta livre: " + q.text });
    for (const o of q.options) {
      group.append(h("label", { class: "choice" }, h("input", { type: "radio", name: q.id, value: o }), h("span", { text: o })));
    }
    if (q.options.length) {
      const radio = h("input", { type: "radio", name: q.id, value: "__other__" });
      other.oninput = () => { radio.checked = true; };
      group.append(h("label", { class: "choice" }, radio, h("span", { text: "Outra resposta" })));
    }
    group.append(other); box.append(group);
  }
}

function renderPlan(m) {
  const p = m.plan, key = "p" + m.plan_hash + m.phase; if (key === S.planKey) return; S.planKey = key;
  $("goal").textContent = p.goal;
  $("assumptions").textContent = p.assumptions.length ? "Premissas: " + p.assumptions.join(" · ") : "";
  const tasks = $("tasks"); clear(tasks);
  p.tasks.forEach((t) => {
    const est = p.estimates.per_task.find((x) => x.task_id === t.id);
    const body = h("div", { class: "min-w-0 flex-1 space-y-1" },
      h("div", { class: "flex flex-wrap items-baseline gap-x-3" }, h("h3", { class: "text-[15px] font-semibold", text: t.title }),
        est ? h("span", { class: "text-[13px] text-muted-foreground", text: "≈ " + fmt(est.seconds) + " · " + num(est.tokens) + " tokens" }) : null),
      h("p", { class: "text-sm", text: t.objective }),
      h("p", { class: "text-[13px] text-muted-foreground", text: "Por quê: " + t.why }));
    if (t.subtasks.length) body.append(h("ul", { class: "list-disc space-y-0.5 pl-5 text-sm" }, t.subtasks.map((s) => h("li", { text: s }))));
    body.append(h("p", { class: "text-[13px] text-muted-foreground", text: "Pronta quando: " + t.done_when.join("; ") }));
    tasks.append(h("li", { class: "row" }, h("span", { class: "badge badge-primary mt-0.5 size-6 justify-center p-0", text: String(t.id) }), body));
  });
  const crit = $("criteria"); clear(crit);
  p.criteria.forEach((c) => crit.append(h("li", { class: "row items-baseline py-2" },
    h("span", { class: "badge", text: c.kind }),
    h("span", { class: "min-w-0 flex-1 text-sm", text: c.description + (c.path ? " — " + c.path : "") }))));
  const e = p.estimates, l = p.limits, dl = $("estimates"); clear(dl);
  const rows = [["Tarefas", e.task_count], ["Tempo estimado", fmt(e.seconds)], ["Tokens esperados", num(e.tokens)],
    ["Velocidade usada", e.tokens_per_second + " tokens/s (" + (e.basis === "measured" ? "medida nesta máquina" : "valor padrão") + ")"],
    ["Limites de segurança", fmt(l.seconds) + " · " + num(l.tokens) + " tokens · " + l.tool_calls + " chamadas"]];
  for (const [k, v] of rows) dl.append(h("dt", { class: "text-muted-foreground", text: k }), h("dd", { class: "font-medium", text: String(v) }));
}

// ---- execution --------------------------------------------------------------------------------
function renderMeters(m) {
  const box = $("meters"), u = m.meter || {}, p = m.plan; if (!p) return; clear(box);
  const items = [
    ["Tempo", "clock", fmt(u.seconds || 0), "estimado " + fmt(p.estimates.seconds), u.seconds || 0, p.limits.seconds],
    ["Tokens", "gauge", num(u.tokens || 0), "estimados " + num(p.estimates.tokens), u.tokens || 0, p.limits.tokens],
    ["Chamadas de ferramenta", "terminal", String(u.tool_calls || 0), "limite " + p.limits.tool_calls, u.tool_calls || 0, p.limits.tool_calls],
  ];
  for (const [name, ic, value, sub, cur, max] of items) {
    const bar = h("div"); bar.style.width = Math.min(100, (100 * cur) / Math.max(1, max)) + "%";
    box.append(h("div", { class: "space-y-1.5" },
      h("div", { class: "flex items-center gap-1.5 text-[13px] text-muted-foreground" }, icon(ic), h("span", { text: name })),
      h("div", { class: "text-xl font-semibold tracking-tight tabular-nums", text: value }),
      h("div", { class: "progress" + (cur / Math.max(1, max) >= 0.8 ? " is-warn" : ""), role: "progressbar", "aria-label": name,
        "aria-valuemin": "0", "aria-valuemax": String(max), "aria-valuenow": String(Math.round(cur)) }, bar),
      h("div", { class: "text-[13px] text-muted-foreground", text: sub })));
  }
}
function logRow(e) {
  const d = e.data;
  const row = (ic, text, tone) => h("div", { class: "flex gap-2 py-0.5 " + (tone || "") }, icon(ic, "mt-[3px] size-3.5"), h("span", { class: "min-w-0 break-words", text }));
  if (e.kind === "phase") return row("circle-dashed", LABEL[d.phase] || d.phase, "text-muted-foreground");
  if (e.kind === "task_start") return row("play", "Tarefa " + d.task + ": " + d.title, "font-semibold");
  if (e.kind === "tool") return row(d.ok ? "terminal" : "circle-x", d.name + " " + JSON.stringify(d.args) + " (" + d.ms + " ms)", d.ok ? "text-muted-foreground" : "text-destructive");
  if (e.kind === "task_end") return row("check", (d.task ? "Tarefa " + d.task : "Correção") + ": " + d.summary + (d.stopped ? " [parou: " + d.stopped + "]" : ""));
  if (e.kind === "validation") return row(d.passed ? "circle-check" : "circle-x", "Validação (tentativa " + d.attempt + "): " + (d.passed ? "aprovada" : "reprovada"), d.passed ? "text-success" : "text-destructive");
  if (e.kind === "error") return row("circle-alert", d.message, "text-destructive");
  return row("circle-dashed", e.kind, "text-muted-foreground");
}
function renderValidation(m) {
  const box = $("validation"); clear(box);
  m.validations.forEach((v) => {
    box.append(h("div", { class: "space-y-1" },
      h("div", { class: "flex items-center gap-2 text-sm font-semibold " + (v.passed ? "text-success" : "text-destructive") },
        icon(v.passed ? "circle-check" : "circle-x"), "Tentativa " + v.attempt + ": " + (v.passed ? "aprovada" : "reprovada")),
      h("ul", {}, v.results.map((r) => h("li", { class: "row items-baseline py-2" },
        icon(r.passed ? "check" : "x", "mt-1 " + (r.passed ? "text-success" : "text-destructive")),
        h("span", { class: "min-w-0 flex-1 text-sm" }, h("span", { class: "font-medium", text: r.description }), h("span", { class: "text-muted-foreground", text: " — " + r.detail })))))));
  });
}
async function renderFiles() {
  const box = $("files"); clear(box); const r = await api("/missions/" + S.mid + "/files");
  if (!r.files.length) { box.append(h("span", { class: "text-sm text-muted-foreground", text: "A pasta está vazia." })); return; }
  for (const f of r.files) {
    const b = h("button", { class: "btn btn-outline btn-sm", type: "button" }, icon("file-text"), h("span", { text: f }));
    b.onclick = async () => { const v = $("fileView"); show(v, true); v.textContent = await api("/missions/" + S.mid + "/files/" + f); };
    box.append(b);
  }
}

// ---- polling ----------------------------------------------------------------------------------
async function poll() {
  clearTimeout(S.timer); if (!S.mid) return;
  let m;
  try { m = await api("/missions/" + S.mid); } catch (e) { $("startErr").textContent = e.message; return; }
  const ev = await api("/missions/" + S.mid + "/events?after=" + S.after); S.after = ev.next;
  const log = $("log"), stick = log.scrollTop + log.clientHeight >= log.scrollHeight - 24;
  for (const e of ev.events) log.append(logRow(e));
  if (stick) log.scrollTop = log.scrollHeight;

  show($("start"), false); show($("recent"), false); show($("status"), true);
  const done = DONE.includes(m.phase);
  const badge = $("phase"); badge.textContent = LABEL[m.phase]; badge.className = "badge " + (TONE[m.phase] || "");
  $("queued").textContent = m.queued ? "Na fila: outra missão está em execução." : "";
  $("missionText").textContent = m.text; $("workspacePath").textContent = m.workspace; $("resultPath").textContent = m.workspace;
  showError(m.error);
  show($("cancel"), !done); show($("again"), done);
  renderRail(m);

  show($("clarify"), m.phase === "clarifying"); if (m.phase === "clarifying") renderQuestions(m);
  const showPlan = !!m.plan && m.phase !== "planning"; show($("planBox"), showPlan);
  if (showPlan) {
    renderPlan(m); S.pending = m.pending;
    show($("approveBar"), m.phase === "awaiting_approval");
    $("planStatus").textContent = m.phase === "awaiting_approval" ? "Aguardando você" : m.approved_hash ? "Aprovado por você" : "";
  }
  const ran = ["executing", "validating"].includes(m.phase) || (done && m.validations.length);
  show($("run"), !!(ran || (m.meter && m.meter.rounds))); if (m.plan) renderMeters(m);
  show($("result"), m.validations.length > 0);
  if (m.validations.length) {
    renderValidation(m);
    const last = m.validations[m.validations.length - 1];
    $("resultStatus").textContent = done ? (last.passed ? "Resultado aprovado" : "Resultado reprovado") : "Em andamento";
    if (done) renderFiles();
  }
  if (!done) S.timer = setTimeout(poll, 1000);
}

// ---- notifications ----------------------------------------------------------------------------
let lastNote = 0, desktopOk = false;
function togglePanel(open) {
  const panel = $("notifPanel"), on = open === undefined ? panel.hidden : open;
  panel.hidden = !on; show(panel, on); $("bell").setAttribute("aria-expanded", String(on));
}
$("bell").onclick = (e) => { e.stopPropagation(); togglePanel(); };
document.addEventListener("click", (e) => { if (!$("notifPanel").contains(e.target)) togglePanel(false); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") togglePanel(false); });
async function pollNotes() {
  try {
    const r = await api("/notifications?unseen=true&after=0");
    const box = $("notes"); clear(box);
    $("badge").textContent = r.messages.length; show($("badge"), r.messages.length > 0);
    if (!r.messages.length) box.append(h("p", { class: "py-4 text-sm text-muted-foreground", text: "Nada novo." }));
    for (const m of r.messages) {
      const open = h("button", { class: "btn btn-outline btn-sm", type: "button", text: "Abrir missão" });
      open.onclick = async () => { await api("/notifications/" + m.id + "/seen", "POST"); togglePanel(false); openMission(m.mission_id); pollNotes(); };
      const dismiss = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Dispensar" });
      dismiss.onclick = async () => { await api("/notifications/" + m.id + "/seen", "POST"); pollNotes(); };
      box.append(h("div", { class: "row" }, h("div", { class: "min-w-0 flex-1 space-y-1" },
        h("p", { class: "text-sm font-semibold", text: m.title }),
        h("p", { class: "text-[13px] whitespace-pre-line text-muted-foreground", text: m.body.replace(/\?mission=\w+/, "").trim() }),
        h("div", { class: "flex gap-2 pt-1" }, open, dismiss))));
      if (m.id > lastNote) { lastNote = m.id; if (desktopOk && document.hidden) new Notification(m.title, { body: m.body.split("\n")[0] }); }
    }
  } catch (e) { /* the server is restarting: try again */ }
  setTimeout(pollNotes, 4000);
}
$("desktop").onclick = async () => {
  if (!("Notification" in window)) { $("desktopNote").textContent = "Este navegador não suporta."; return; }
  desktopOk = (await Notification.requestPermission()) === "granted";
  $("desktopNote").textContent = desktopOk ? "Ativado" : "Permissão negada";
};

// ---- instructions and schedules (settings sheet) ------------------------------------------------
function updateSchedWith() {
  const model = $("model").value.trim();
  $("schedWith").textContent = "Usa o que está na tela de nova missão: " + BACKENDS[chosen("backend")] +
    (model ? " · " + model : "") + " · esforço " + EFFORTS[chosen("effort")].toLowerCase() + ".";
}
$("model").oninput = updateSchedWith;
function selectTab(which) {
  const instr = which === "instr";
  $("tabInstr").setAttribute("aria-selected", String(instr)); $("tabSched").setAttribute("aria-selected", String(!instr));
  show($("paneInstr"), instr); show($("paneSched"), !instr);
}
$("tabInstr").onclick = () => selectTab("instr"); $("tabSched").onclick = () => selectTab("sched");
$("openSettings").onclick = () => { updateSchedWith(); loadSettings(); $("settings").showModal(); };
$("closeSettings").onclick = () => $("settings").close();
$("settings").addEventListener("click", (e) => { if (e.target === $("settings")) $("settings").close(); });
async function loadSettings() {
  const m = await api("/memory"); $("instructions").value = m.instructions;
  const list = await api("/schedules"), box = $("schedules"); clear(box);
  if (!list.length) box.append(h("p", { class: "text-sm text-muted-foreground", text: "Nenhuma missão recorrente." }));
  for (const s of list) {
    const cancel = h("button", { class: "btn btn-destructive btn-sm", type: "button" }, icon("trash-2"), h("span", { text: "Cancelar" }));
    cancel.onclick = async () => { await api("/schedules/" + s.id, "DELETE"); loadSettings(); };
    box.append(h("div", { class: "row" }, h("div", { class: "min-w-0 flex-1" },
      h("p", { class: "text-sm font-medium", text: s.mission.slice(0, 90) }),
      h("p", { class: "text-[13px] text-muted-foreground", text: "a cada " + Math.round(s.every_seconds / 60) + " min · próxima: " + new Date(s.next_due * 1000).toLocaleString("pt-BR") })), cancel));
  }
}
$("saveInstr").onclick = async () => {
  try { await api("/memory/instructions", "PUT", { text: $("instructions").value }); $("instrNote").textContent = "Salvo."; }
  catch (e) { $("instrNote").textContent = e.message; }
};
$("addSched").onclick = async () => {
  $("schedErr").textContent = "";
  try {
    await api("/schedules", "POST", { mission: $("schedMission").value, every_minutes: parseInt($("schedEvery").value, 10),
      backend: chosen("backend"), model: $("model").value, effort: chosen("effort") });
    $("schedMission").value = ""; loadSettings();
  } catch (e) { $("schedErr").textContent = e.message; }
};

init().then(() => { pollNotes(); }).catch((e) => { $("startErr").textContent = e.message; });

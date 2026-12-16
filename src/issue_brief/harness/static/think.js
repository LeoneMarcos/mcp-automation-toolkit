// The model's reasoning: a live card that reveals the text as it arrives, and the same light
// formatting for thoughts that are already finished. Text only ever goes in through
// textContent, never innerHTML. Loaded before app.js; uses its helpers (h, icon, agent, T, fmt)
// only when called.

const BULLET = /^\s*(?:[-*•]|\d+[.)])\s+/;

function inlineText(text) {
  const out = document.createDocumentFragment();
  const token = /(\*\*[^*\n]+\*\*|`[^`\n]+`)/g;
  let last = 0, m;
  while ((m = token.exec(text))) {
    if (m.index > last) out.append(text.slice(last, m.index));
    const raw = m[0];
    out.append(raw.startsWith("**") ? h("strong", { class: "text-foreground", text: raw.slice(2, -2) })
      : h("code", { class: "think-code", text: raw.slice(1, -1) }));
    last = m.index + raw.length;
  }
  if (last < text.length) out.append(text.slice(last));
  return out;
}

// Paragraphs, bullet lists and bold or heading lines, which is how models write their thinking.
function thoughtBlocks(text) {
  const blocks = [];
  for (const block of String(text).replace(/\r/g, "").trim().split(/\n{2,}/)) {
    const lines = block.split("\n").filter((l) => l.trim());
    if (!lines.length) continue;
    if (lines.every((l) => BULLET.test(l))) {
      blocks.push(h("ul", { class: "think-list" }, lines.map((l) => h("li", {}, inlineText(l.replace(BULLET, ""))))));
      continue;
    }
    const heading = lines.length === 1 && /^(?:#{1,4}\s+.+|\*\*[^*\n]+\*\*:?)$/.test(lines[0].trim());
    blocks.push(h("p", { class: heading ? "think-title" : "think-p" },
      inlineText(heading ? lines[0].trim().replace(/^#{1,4}\s+/, "") : lines.join("\n"))));
  }
  return blocks;
}

// A finished thought: one quiet line that opens to the full text.
function thoughtDetails(text) {
  const first = String(text).replace(/[*`#>_-]/g, "").trim().split("\n")[0].slice(0, 90);
  return h("details", { class: "think-done group/t" },
    h("summary", {}, icon("brain", "size-3.5 shrink-0"), h("span", { class: "shrink-0", text: T("Reasoning") }),
      h("span", { class: "min-w-0 flex-1 truncate font-normal opacity-70", text: first }),
      icon("chevron-down", "size-3.5 shrink-0 transition-transform group-open/t:rotate-180")),
    h("div", { class: "think-done-body" }, thoughtBlocks(text)));
}

// ---- live card --------------------------------------------------------------------------------
const LIVE = { text: "", shown: "", frame: 0, drawn: 0, body: null, time: null, started: 0 };
const REDUCED = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;

function buildLive(box) {
  LIVE.body = h("div", { class: "think-body", tabindex: "0", role: "log", "aria-label": T("Model reasoning") });
  LIVE.time = h("span", { class: "meta ml-auto tabular-nums" });
  box.replaceChildren(agent(h("div", { class: "think-card" },
    h("div", { class: "think-head" }, icon("brain", "think-pulse"), h("span", { text: T("Thinking") }), LIVE.time),
    LIVE.body)));
  box.hidden = false;
}

function drawLive() {
  const body = LIVE.body, scroller = $("scroller");
  if (!body) return;
  const stickBody = body.scrollHeight - body.scrollTop - body.clientHeight < 48;
  const stickPage = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 120;
  body.replaceChildren(...thoughtBlocks(LIVE.shown), h("span", { class: "think-caret" }));
  if (stickBody) body.scrollTop = body.scrollHeight;
  if (stickPage) scroller.scrollTop = scroller.scrollHeight;
  LIVE.drawn = performance.now();
}

function liveStep(now) {
  LIVE.frame = 0;
  const backlog = LIVE.text.length - LIVE.shown.length;
  if (backlog > 0) {
    // Catch up with what the server has in about half a second, however much arrived at once.
    const n = REDUCED ? backlog : Math.max(2, Math.ceil(backlog / 28));
    LIVE.shown = LIVE.text.slice(0, LIVE.shown.length + n);
    if (now - LIVE.drawn > 40 || LIVE.shown.length === LIVE.text.length) drawLive();
    LIVE.frame = requestAnimationFrame(liveStep);
  }
}

// text: the reasoning so far, or empty when there is none; seconds: how long the model has been at it.
function liveThinking(text, seconds) {
  const box = $("live");
  if (!text) {
    cancelAnimationFrame(LIVE.frame); LIVE.frame = 0;
    LIVE.text = LIVE.shown = ""; LIVE.body = LIVE.time = null;
    box.hidden = true; box.replaceChildren();
    return;
  }
  if (box.hidden || !LIVE.body) buildLive(box);
  LIVE.started = performance.now() - (seconds || 0) * 1000;
  if (!text.startsWith(LIVE.shown)) LIVE.shown = ""; // a new reply started
  LIVE.text = text;
  if (!LIVE.frame) LIVE.frame = requestAnimationFrame(liveStep);
  tickLive();
}
function tickLive() {
  if (LIVE.time) LIVE.time.textContent = fmt((performance.now() - LIVE.started) / 1000);
}
setInterval(tickLive, 1000);

"""Optional screenshot subprocess. No file://, server token, network or persistent profile.

After the startup screenshot, an interactive page also gets a short flow test: it clicks the
start control, presses the usual game keys, waits in real time and records what observably
changed. This process only reports facts; the harness decides the verdict.
"""

import base64
import json
import sys
from importlib import import_module
from typing import Any
from urllib.parse import quote, unquote, urlsplit

WAIT_MS = 2500  # real time for game loops and animations to run after the interaction
KEYS = ("ArrowRight", "ArrowLeft", "ArrowDown", "ArrowUp", "Space", "d", "a", "s", "w", "Enter")
TYPED = "12"
PIXEL_DELTA = 32  # a pixel changed above this per-channel difference (antialiasing stays below)
CANVAS_PIXELS = 32  # changed pixels inside the main canvas that prove it redrew
PAGE_PIXELS = 64  # changed pixels elsewhere on the page

# Records which keyboard listeners the page registers, before any page script runs.
LISTENERS = """(() => {
  const wanted = new Set(["keydown", "keyup", "keypress"]);
  const seen = new Set();
  const add = EventTarget.prototype.addEventListener;
  EventTarget.prototype.addEventListener = function (type, ...rest) {
    if (wanted.has(type)) seen.add(type);
    return add.call(this, type, ...rest);
  };
  Object.defineProperty(window, "__harnessKeys", { value: seen });
})();"""

# Picks the controls to use and starts watching the DOM. Nothing on the page is changed.
SURVEY = """() => {
  const shown = (el) => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 2 && r.height > 2 && s.visibility !== "hidden" && s.display !== "none"
      && r.bottom > 0 && r.right > 0 && r.top < innerHeight && r.left < innerWidth;
  };
  const usable = (el) => shown(el) && !el.disabled && el.getAttribute("aria-disabled") !== "true";
  const label = (el) => (el.innerText || el.value || el.getAttribute("aria-label")
    || el.title || "").trim().replace(/\\s+/g, " ").slice(0, 40);
  const startWords = new RegExp("(^|[^\\\\p{L}])(start|play|begin|new game|restart|iniciar"
    + "|jogar|come[cç]ar|novo jogo|reiniciar)($|[^\\\\p{L}])", "iu");
  const buttons = [...document.querySelectorAll(
    "button, [role=button], input[type=button], input[type=submit], [onclick]")].filter(usable);
  const links = [...document.querySelectorAll("a[href]")].filter(usable);
  const start = [...buttons, ...links].find((el) => startWords.test(label(el))) || buttons[0];
  const fields = [...document.querySelectorAll(
    "textarea, [contenteditable=''], [contenteditable=true], input:not([type]), "
    + "input[type=text], input[type=number], input[type=search]")].filter(usable);
  const others = [...document.querySelectorAll("select, input:not([type=hidden])")].filter(usable);
  const canvases = [...document.querySelectorAll("canvas")].filter(shown);
  const area = (c) => c.getBoundingClientRect().width * c.getBoundingClientRect().height;
  const canvas = canvases.sort((a, b) => area(b) - area(a))[0];
  const handlers = [window, document, document.body].some((t) => t
    && (t.onkeydown || t.onkeyup || t.onkeypress));
  const controls = [];
  if (buttons.length) controls.push("buttons");
  if (fields.length || others.length) controls.push("inputs");
  if (canvases.length) controls.push("canvas");
  const flow = { start: start || null, field: fields[0] || null, canvas: canvas || null,
    mutations: 0 };
  Object.defineProperty(window, "__harnessFlow", { value: flow });
  new MutationObserver((list) => { flow.mutations += list.length; })
    .observe(document, { subtree: true, childList: true, attributes: true, characterData: true });
  return {
    controls,
    listening: handlers || window.__harnessKeys.size > 0,
    start: start ? label(start) || start.tagName.toLowerCase() : "",
    field: Boolean(fields[0]),
    canvas: Boolean(canvas),
  };
}"""

# What a user can read, ignoring the field the test typed into, plus where to look for pixels.
STATE = """() => {
  const flow = window.__harnessFlow;
  const skip = flow.field;
  const values = [...document.querySelectorAll("input, textarea, select")]
    .filter((el) => el !== skip).map((el) => el.type === "checkbox" || el.type === "radio"
      ? String(el.checked) : el.value);
  const rect = (el) => {
    if (!el || !el.isConnected) return [];
    const r = el.getBoundingClientRect();
    return [[Math.floor(r.left) - 2, Math.floor(r.top) - 2, Math.ceil(r.width) + 4,
      Math.ceil(r.height) + 4]];
  };
  return {
    text: document.title + "\\n" + (document.body ? document.body.innerText : "") + "\\n"
      + values.join("\\n"),
    typed: skip && skip.isConnected ? (skip.value ?? skip.innerText) : null,
    mutations: flow.mutations,
    canvas: rect(flow.canvas),
    field: rect(skip),
    scroll: [scrollX, scrollY],
  };
}"""

# Compares two screenshots in a blank page, so the host needs no image library.
DIFF = """async ([a, b, regions, mask, delta]) => {
  const load = (src) => new Promise((ok, no) => {
    const img = new Image(); img.onload = () => ok(img); img.onerror = no;
    img.src = "data:image/png;base64," + src;
  });
  const [x, y] = await Promise.all([load(a), load(b)]);
  const w = x.width, h = x.height;
  const pixels = (img) => {
    const c = new OffscreenCanvas(w, h), g = c.getContext("2d", { willReadFrequently: true });
    g.drawImage(img, 0, 0);
    return g.getImageData(0, 0, w, h).data;
  };
  const p = pixels(x), q = pixels(y);
  const within = (px, py, list) => list.some(([rx, ry, rw, rh]) =>
    px >= rx && px < rx + rw && py >= ry && py < ry + rh);
  let page = 0, region = 0;
  for (let py = 0; py < h; py++) {
    for (let px = 0; px < w; px++) {
      if (mask.length && within(px, py, mask)) continue;
      const i = (py * w + px) * 4;
      const d = Math.max(Math.abs(p[i] - q[i]), Math.abs(p[i + 1] - q[i + 1]),
        Math.abs(p[i + 2] - q[i + 2]));
      if (d <= delta) continue;
      if (regions.length && within(px, py, regions)) region++; else page++;
    }
  }
  return { page, region };
}"""


def shot(page: Any) -> bytes:
    data: bytes = page.screenshot(type="png", animations="disabled")
    return data


def encode(png: bytes) -> str:
    return base64.b64encode(png).decode("ascii")


def flow_test(page: Any, browser: Any, before: bytes, claimed: bool) -> dict[str, Any]:
    """Interact like a first-time user and report what observably changed."""
    survey = page.evaluate(SURVEY)
    applicable = bool(survey["controls"] or survey["listening"] or claimed)
    report: dict[str, Any] = {
        "applicable": applicable,
        "controls": survey["controls"],
        "listening": survey["listening"],
        "actions": [],
        "changed": [],
        "canvas_live": None,
        "after": "",
    }
    if not applicable:
        return report
    initial = page.evaluate(STATE)
    actions: list[str] = report["actions"]

    def click(name: str) -> None:
        element = page.evaluate_handle(f"() => window.__harnessFlow.{name}").as_element()
        try:
            element.click(timeout=1500)
        except Exception:  # covered by another element: click where it is drawn
            box = element.bounding_box()
            if box:
                page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)

    if survey["field"]:
        click("field")
        page.keyboard.type(TYPED)
        page.keyboard.press("Enter")
        actions.append("type")
    if survey["start"]:
        click("start")
        actions.append("click:" + survey["start"])
    elif survey["canvas"]:
        click("canvas")
        actions.append("click:canvas")
    else:
        page.mouse.click(640, 360)
        actions.append("click:page")
    page.wait_for_timeout(300)
    started = shot(page)
    for key in KEYS:
        page.keyboard.press(key)
        page.wait_for_timeout(60)
    actions.append("keys")
    page.wait_for_timeout(WAIT_MS)
    actions.append(f"wait:{WAIT_MS}")
    try:
        final = page.evaluate(STATE)
        # Hover, focus rings and scrolling come from the test itself, not from the app.
        page.mouse.move(0, 0)
        page.evaluate(
            "([x, y]) => { document.activeElement?.blur?.(); window.scrollTo(x, y); }",
            initial["scroll"],
        )
        page.wait_for_timeout(120)
    except Exception:  # the page navigated away: compare pixels only
        final = None
    after = shot(page)
    report["after"] = encode(after)
    regions = initial["canvas"] or (final or {}).get("canvas", [])
    mask = initial["field"] + (final or {}).get("field", [])
    blank = browser.new_page()
    try:
        moved = blank.evaluate(DIFF, [encode(before), report["after"], regions, mask, PIXEL_DELTA])
        if regions:
            live = blank.evaluate(
                DIFF, [encode(started), report["after"], regions, mask, PIXEL_DELTA]
            )
            report["canvas_live"] = live["region"] >= CANVAS_PIXELS
    finally:
        blank.close()
    changed: list[str] = report["changed"]
    if moved["region"] >= CANVAS_PIXELS:
        changed.append("canvas")
    if moved["page"] >= PAGE_PIXELS:
        changed.append("pixels")
    if final is None:
        changed.append("navigation")
    else:
        if final["mutations"] or final["text"] != initial["text"]:
            changed.append("dom")
        if survey["field"] and final["typed"] not in (None, TYPED):
            changed.append("input")
    return report


def main() -> None:
    bundle = json.load(sys.stdin.buffer)
    root = "https://preview.invalid/"
    url = root + quote(bundle["entry"])
    policy = sys.argv[1].format(root=root)
    errors: list[str] = []
    during: list[str] = []
    sink = [errors]  # errors after the startup screenshot belong to the interaction

    def record(text: str) -> None:
        item = text.replace(root, "")[:350]
        target = sink[-1]
        if item not in target and len(target) < 12:
            target.append(item)

    def serve(route: Any) -> None:
        request = route.request
        path = unquote(urlsplit(request.url).path[1:])
        if not request.url.startswith(root) or request.method != "GET":
            route.abort()
            return
        if path not in bundle["files"]:
            record(f"404 · {path}")
            route.fulfill(status=404, body="", headers={"Access-Control-Allow-Origin": "null"})
            return
        mime, encoded = bundle["files"][path]
        route.fulfill(
            body=base64.b64decode(encoded),
            content_type=mime,
            headers={"Content-Security-Policy": policy, "Access-Control-Allow-Origin": "null"},
        )

    with import_module("playwright.sync_api").sync_playwright() as playwright:
        browser = playwright.chromium.launch(chromium_sandbox=True, timeout=8000)
        try:
            page = browser.new_page(
                viewport={"width": 1280, "height": 720},
                offline=True,
                service_workers="block",
                accept_downloads=False,
            )
            page.set_default_timeout(4000)
            page.add_init_script(LISTENERS)
            page.on("pageerror", lambda err: record(f"{err.name}: {err.message}"))
            page.on("console", lambda msg: record(msg.text) if msg.type == "error" else None)
            page.on("requestfailed", lambda req: record(f"{req.failure} · {req.url}"))
            page.route("**/*", serve)
            page.goto(url, wait_until="load")
            page.wait_for_timeout(1200)  # allow a canvas game to paint its first frames
            png = shot(page)
            flow: dict[str, Any] | None = None
            if bundle.get("flow"):
                sink.append(during)
                try:
                    flow = flow_test(page, browser, png, bool(bundle.get("claimed")))
                except Exception as error:  # report it; never hide the startup evidence
                    flow = {"applicable": True, "incomplete": type(error).__name__, "after": ""}
                flow["errors"] = during
            print(json.dumps({"image": encode(png), "errors": errors, "flow": flow}))
        finally:
            browser.close()


if __name__ == "__main__":
    main()

"""The executor's browser, as a long-lived subprocess. No file://, server token, network or profile.

The harness starts this once per self-test and sends it one JSON command per line; each answer is
one JSON line. It only reports facts (what the page shows, what changed, what the console said):
the executor decides from them whether its work runs. Started with `python -I`, so nothing from
the workspace can be imported. Separate from the harness for Windows event-loop compatibility.

Commands: open, screenshot, click, keys, type, gamepad_connect, gamepad, wait, console, dom, close.
"""

import base64
import ipaddress
import json
import re
import socket
import sys
from importlib import import_module
from typing import Any
from urllib.parse import quote, unquote, urlsplit

EXTERNAL_KINDS = {"image", "font", "stylesheet"}
PRIVATE_SUFFIXES = (".local", ".localhost", ".internal")


def public_host(host: str) -> bool:
    """True only when every address the name resolves to is public. A name that points at a
    private, loopback or link-local address (an intranet service) is not a place to fetch from."""
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        return bool(infos) and all(
            ipaddress.ip_address(str(info[4][0]).split("%")[0]).is_global for info in infos
        )
    except (OSError, ValueError):
        return False


def allow_external(url: str, method: str, kind: str) -> bool:
    """Images, fonts and CSS from a public https host are fetched for real; nothing else leaves.
    (Same rule in render.py and browser_session.py: these scripts run isolated and cannot share
    a module.)"""
    if method != "GET" or kind not in EXTERNAL_KINDS:
        return False
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if (
        parts.scheme != "https"
        or not host
        or host == "localhost"
        or host.endswith(PRIVATE_SUFFIXES)
    ):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return public_host(host)
    return False
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if (
        parts.scheme != "https"
        or not host
        or host == "localhost"
        or host.endswith(PRIVATE_SUFFIXES)
    ):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return True
    return False


PIXEL_DELTA = 32  # a pixel changed above this per-channel difference (antialiasing stays below)
BUTTONS = {
    "a": 0, "b": 1, "x": 2, "y": 3, "lb": 4, "rb": 5, "lt": 6, "rt": 7, "select": 8, "back": 8,
    "start": 9, "ls": 10, "rs": 11, "up": 12, "down": 13, "left": 14, "right": 15, "home": 16,
}  # fmt: skip
AXES = {"left_x": 0, "left_y": 1, "right_x": 2, "right_y": 3}

# Before any page script: records the inputs the page listens to, and plugs in a virtual
# standard-mapping gamepad behind the Gamepad API. Nothing else on the page is changed.
INSTRUMENT = """(() => {
  const watched = new Set(["keydown", "keyup", "keypress", "gamepadconnected"]);
  const seen = new Set();
  const add = EventTarget.prototype.addEventListener;
  EventTarget.prototype.addEventListener = function (type, ...rest) {
    if (watched.has(type)) seen.add(type);
    return add.call(this, type, ...rest);
  };
  const pad = {
    id: "Virtual gamepad (STANDARD GAMEPAD Vendor: 0000 Product: 0000)", index: 0,
    connected: false, mapping: "standard", timestamp: 0, axes: [0, 0, 0, 0],
    buttons: Array.from({ length: 17 }, () => ({ pressed: false, touched: false, value: 0 })),
    vibrationActuator: null,
  };
  let polled = false;
  Object.defineProperty(Navigator.prototype, "getGamepads", {
    configurable: true,
    value: function () { polled = true; return [pad.connected ? pad : null, null, null, null]; },
  });
  const state = {
    seen, pad, polled: () => polled,
    connect() {
      if (pad.connected) return false;
      pad.connected = true; pad.timestamp = performance.now();
      const event = new Event("gamepadconnected");
      Object.defineProperty(event, "gamepad", { value: pad });
      window.dispatchEvent(event);
      return true;
    },
    set(buttons, axes) {
      for (const [i, on] of buttons) {
        pad.buttons[i] = { pressed: on, touched: on, value: on ? 1 : 0 };
      }
      for (const [i, v] of axes) pad.axes[i] = v;
      pad.timestamp = performance.now();
    },
  };
  Object.defineProperty(window, "__harness", { value: state });
})();"""

# What the page offers to a first-time user. Read-only.
SURVEY = """() => {
  const shown = (el) => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 2 && r.height > 2 && s.visibility !== "hidden" && s.display !== "none";
  };
  const label = (el) => (el.innerText || el.value || el.getAttribute("aria-label")
    || el.title || "").trim().replace(/\\s+/g, " ").slice(0, 40);
  const buttons = [...document.querySelectorAll(
    "button, [role=button], input[type=button], input[type=submit], [onclick]")].filter(shown);
  const inputs = [...document.querySelectorAll("input:not([type=hidden]), textarea, select")]
    .filter(shown);
  const canvases = [...document.querySelectorAll("canvas")].filter(shown);
  const area = (c) => c.getBoundingClientRect().width * c.getBoundingClientRect().height;
  const canvas = canvases.sort((a, b) => area(b) - area(a))[0];
  const h = window.__harness;
  const handlers = [window, document, document.body].some((t) => t
    && (t.onkeydown || t.onkeyup || t.onkeypress));
  // The canvas's drawing area, without its CSS border.
  const b = canvas ? canvas.getBoundingClientRect() : null;
  const r = b && { left: b.left + canvas.clientLeft, top: b.top + canvas.clientTop,
    width: canvas.clientWidth, height: canvas.clientHeight };
  return {
    title: document.title,
    buttons: buttons.slice(0, 12).map(label).filter(Boolean),
    inputs: inputs.length,
    canvas: r ? [Math.floor(r.left), Math.floor(r.top), Math.ceil(r.width), Math.ceil(r.height)]
      : [],
    keys: handlers || ["keydown", "keyup", "keypress"].some((k) => h.seen.has(k)),
    gamepad: h.polled() || h.seen.has("gamepadconnected") || Boolean(window.ongamepadconnected),
  };
}"""

TEXT = """() => (document.body ? document.body.innerText : "").replace(/\\s+/g, " ").trim()"""

DOM = """(selector) => {
  const describe = (el) => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    const visible = r.width > 0 && r.height > 0 && s.visibility !== "hidden"
      && s.display !== "none";
    const text = (el.innerText ?? el.textContent ?? "").replace(/\\s+/g, " ").trim();
    return {
      tag: el.tagName.toLowerCase(), id: el.id || "",
      class: String(el.className || "").slice(0, 60), text: text.slice(0, 120),
      value: el.value === undefined ? null : String(el.value).slice(0, 60),
      visible, box: [Math.round(r.left), Math.round(r.top), Math.round(r.width),
        Math.round(r.height)],
    };
  };
  const found = [...document.querySelectorAll(selector)];
  return { count: found.length, elements: found.slice(0, 20).map(describe) };
}"""

# Compares two screenshots in a blank page, so the host needs no image library.
DIFF = """async ([a, b, region, delta]) => {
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
  const [rx, ry, rw, rh] = region.length ? region : [0, 0, 0, 0];
  let page = 0, inside = 0;
  for (let py = 0; py < h; py++) {
    for (let px = 0; px < w; px++) {
      const i = (py * w + px) * 4;
      const d = Math.max(Math.abs(p[i] - q[i]), Math.abs(p[i + 1] - q[i + 1]),
        Math.abs(p[i + 2] - q[i + 2]));
      if (d <= delta) continue;
      page++;
      if (px >= rx && px < rx + rw && py >= ry && py < ry + rh) inside++;
    }
  }
  return { page: page / (w * h), canvas: rw * rh ? inside / (rw * rh) : null };
}"""


def percent(value: float) -> str:
    return f"{value * 100:.1f}%" if value else "0%"


class Session:
    def __init__(self, playwright: Any, policy: str) -> None:
        self.root = "https://preview.invalid/"
        self.policy = policy.format(root=self.root)
        self.browser = playwright.chromium.launch(chromium_sandbox=True, timeout=8000)
        self.page: Any = None
        self.files: dict[str, tuple[str, str]] = {}
        self.errors: list[str] = []  # console and script errors not yet reported
        self.last = ""  # last screenshot, base64
        self.canvas: list[int] = []
        self.shots = 0

    def record(self, text: str) -> None:
        item = text.replace(self.root, "")[:350]
        if item not in self.errors and len(self.errors) < 20:
            self.errors.append(item)

    def serve(self, route: Any) -> None:
        request = route.request
        path = unquote(urlsplit(request.url).path[1:])
        if not request.url.startswith(self.root):
            if allow_external(request.url, request.method, request.resource_type):
                route.continue_()
            else:
                route.abort()
            return
        if request.method != "GET":
            route.abort()
            return
        if path not in self.files:
            self.record(f"404 · {path}")
            route.fulfill(status=404, body="", headers={"Access-Control-Allow-Origin": "null"})
            return
        mime, encoded = self.files[path]
        route.fulfill(
            body=base64.b64decode(encoded),
            content_type=mime,
            headers={"Content-Security-Policy": self.policy, "Access-Control-Allow-Origin": "null"},
        )

    def require_page(self) -> Any:
        if self.page is None:
            raise ValueError("No page is open. Call browser_open first.")
        return self.page

    def console(self) -> list[str]:
        found, self.errors = self.errors, []
        return found

    # -- commands -----------------------------------------------------------------------------
    def open(self, entry: str, files: dict[str, list[str]]) -> dict[str, Any]:
        if self.page is not None:
            self.page.close()
        self.files = {k: (v[0], v[1]) for k, v in files.items()}
        self.errors, self.last = [], ""
        page = self.browser.new_page(
            viewport={"width": 1280, "height": 720},
            offline=False,
            service_workers="block",
            accept_downloads=False,
        )
        page.set_default_timeout(4000)
        page.add_init_script(INSTRUMENT)
        page.on("pageerror", lambda err: self.record(f"{err.name}: {err.message}"))
        page.on("console", lambda msg: self.record(msg.text) if msg.type == "error" else None)
        page.on("requestfailed", lambda req: self.record(f"{req.failure} · {req.url}"))
        page.route("**/*", self.serve)
        self.page = page
        page.goto(self.root + quote(entry), wait_until="load")
        page.wait_for_timeout(800)  # let a canvas paint its first frames
        survey = page.evaluate(SURVEY)
        self.canvas = survey["canvas"]
        return {"survey": survey, "text": page.evaluate(TEXT)[:400]}

    def screenshot(self) -> dict[str, Any]:
        page = self.require_page()
        png = page.screenshot(type="png", animations="disabled")
        image = base64.b64encode(png).decode("ascii")
        change = None
        if self.last:
            blank = self.browser.new_page()
            try:
                change = blank.evaluate(DIFF, [self.last, image, self.canvas, PIXEL_DELTA])
            finally:
                blank.close()
        self.last = image
        self.shots += 1
        return {"image": image, "change": change, "text": page.evaluate(TEXT)[:400]}

    def click(self, target: str) -> dict[str, Any]:
        page = self.require_page()
        target = target.strip()
        point = re.fullmatch(r"(\d{1,4})\s*,\s*(\d{1,4})", target)
        if point:
            page.mouse.click(int(point[1]), int(point[2]))
            return {"clicked": f"point {point[1]},{point[2]}"}
        if target.lower() in {"page", "body"}:
            page.mouse.click(640, 360)
            return {"clicked": "the middle of the page"}
        try:
            locator = page.locator(target)
            count = locator.count()
        except Exception:  # not a selector: treat it as visible text
            count = 0
        if not count:
            locator = page.get_by_text(target, exact=False)
            if not locator.count():
                raise ValueError(f"Nothing on the page matches {target!r}.")
        element = locator.first
        try:
            element.click(timeout=2000)
        except Exception:  # covered by another element: click where it is drawn
            box = element.bounding_box()
            if not box:
                raise ValueError(f"{target!r} is not visible, so it cannot be clicked.") from None
            page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.wait_for_timeout(150)
        return {"clicked": target}

    def keys(self, keys: list[str], hold_ms: int) -> dict[str, Any]:
        page = self.require_page()
        for key in keys:
            page.keyboard.down(key)
            page.wait_for_timeout(hold_ms)
            page.keyboard.up(key)
            page.wait_for_timeout(40)
        return {"pressed": keys}

    def type(self, text: str) -> dict[str, Any]:
        self.require_page().keyboard.type(text)
        return {"typed": len(text)}

    def gamepad_connect(self) -> dict[str, Any]:
        page = self.require_page()
        fresh = page.evaluate("() => window.__harness.connect()")
        page.wait_for_timeout(100)
        return {"connected": True, "already": not fresh}

    def gamepad(self, buttons: list[str], axes: dict[str, float], hold_ms: int) -> dict[str, Any]:
        page = self.require_page()
        if not page.evaluate("() => window.__harness.pad.connected"):
            raise ValueError("The virtual gamepad is not connected. Call gamepad_connect first.")
        pressed = [[BUTTONS[b], True] for b in buttons]
        moved = [[AXES[a], max(-1.0, min(1.0, float(v)))] for a, v in axes.items()]
        page.evaluate("([b, a]) => window.__harness.set(b, a)", [pressed, moved])
        page.wait_for_timeout(hold_ms)  # games poll the pad once per frame
        page.evaluate(
            "([b, a]) => window.__harness.set(b, a)",
            [[[i, False] for i, _ in pressed], [[i, 0] for i, _ in moved]],
        )
        page.wait_for_timeout(50)
        return {
            "buttons": buttons,
            "axes": axes,
            "polled": page.evaluate("() => window.__harness.polled()"),
        }

    def wait(self, ms: int) -> dict[str, Any]:
        self.require_page().wait_for_timeout(ms)
        return {"waited": ms}

    def dom(self, selector: str) -> dict[str, Any]:
        page = self.require_page()
        result: dict[str, Any] = page.evaluate(DOM, selector or "body")
        if not selector:
            result["survey"] = page.evaluate(SURVEY)
        return result

    def close(self) -> None:
        self.browser.close()


def handle(session: Session, command: dict[str, Any]) -> dict[str, Any]:
    op = command.get("op")
    if op == "open":
        return session.open(str(command["entry"]), command["files"])
    if op == "screenshot":
        return session.screenshot()
    if op == "click":
        return session.click(str(command.get("target", "")))
    if op == "keys":
        return session.keys([str(k) for k in command["keys"]], int(command.get("hold_ms", 80)))
    if op == "type":
        return session.type(str(command.get("text", "")))
    if op == "gamepad_connect":
        return session.gamepad_connect()
    if op == "gamepad":
        return session.gamepad(
            [str(b) for b in command.get("buttons", [])],
            {str(k): float(v) for k, v in dict(command.get("axes", {})).items()},
            int(command.get("hold_ms", 200)),
        )
    if op == "wait":
        return session.wait(int(command.get("ms", 500)))
    if op == "console":
        return {}
    if op == "dom":
        return session.dom(str(command.get("selector", "")))
    raise ValueError(f"Unknown command {op!r}.")


def reply(data: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(data) + "\n")
    sys.stdout.flush()


def main() -> None:
    try:
        sync_api = import_module("playwright.sync_api")
    except ImportError:
        reply({"ok": False, "error": "unavailable: Playwright is not installed"})
        return
    with sync_api.sync_playwright() as playwright:
        try:
            session = Session(playwright, sys.argv[1])
        except Exception as error:
            reply({"ok": False, "error": f"unavailable: {type(error).__name__}: {error}"[:600]})
            return
        reply({"ok": True, "ready": True})
        try:
            for line in sys.stdin:
                command = json.loads(line)
                if command.get("op") == "close":
                    break
                try:
                    data = handle(session, command)
                    data["ok"] = True
                except Exception as error:  # report it to the executor; the session goes on
                    message = str(error).split("\n")[0][:300]
                    data = {"ok": False, "error": f"{type(error).__name__}: {message}"}
                if session.page is not None:
                    data["console"] = session.console()
                reply(data)
        finally:
            session.close()


if __name__ == "__main__":
    main()

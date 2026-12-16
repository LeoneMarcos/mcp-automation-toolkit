"""Startup check subprocess: does the page load, and what errors does it print while loading.

A mechanical gate with literal feedback (the error text). How the page behaves when used is
the executor's own self-test (browser_session.py). No file://, server token, network or
persistent profile.
"""

import base64
import ipaddress
import json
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


def shot(page: Any) -> bytes:
    data: bytes = page.screenshot(type="png", animations="disabled")
    return data


def encode(png: bytes) -> str:
    return base64.b64encode(png).decode("ascii")


def main() -> None:
    bundle = json.load(sys.stdin.buffer)
    root = "https://preview.invalid/"
    url = root + quote(bundle["entry"])
    policy = sys.argv[1].format(root=root)
    errors: list[str] = []

    def record(text: str) -> None:
        item = text.replace(root, "")[:350]
        if item not in errors and len(errors) < 12:
            errors.append(item)

    def serve(route: Any) -> None:
        request = route.request
        path = unquote(urlsplit(request.url).path[1:])
        if not request.url.startswith(root):
            if allow_external(request.url, request.method, request.resource_type):
                route.continue_()
            else:
                route.abort()
            return
        if request.method != "GET":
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
                offline=False,
                service_workers="block",
                accept_downloads=False,
            )
            page.set_default_timeout(4000)
            page.on("pageerror", lambda err: record(f"{err.name}: {err.message}"))
            page.on("console", lambda msg: record(msg.text) if msg.type == "error" else None)
            page.on("requestfailed", lambda req: record(f"{req.failure} · {req.url}"))
            page.route("**/*", serve)
            page.goto(url, wait_until="load")
            page.wait_for_timeout(1200)  # allow a canvas game to paint its first frames
            png = shot(page)
            print(json.dumps({"image": encode(png), "errors": errors}))
        finally:
            browser.close()


if __name__ == "__main__":
    main()

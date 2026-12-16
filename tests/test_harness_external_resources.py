"""Images, fonts and CSS from public https hosts are allowed; scripts and the network are not."""

import socket

import pytest

from issue_brief.harness import artifacts, browser_session, render

PRIVATE_NAMES = {"intranet.example.com": "10.0.0.5", "loopback.example.com": "127.0.0.1"}
FONTS = "https://fonts.googleapis.com/css2?family=Bungee"
IMAGE = "https://via.placeholder.com/300x300"


@pytest.fixture(autouse=True)
def dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """No network in tests: a name resolves to a public address unless it is listed as private."""

    def lookup(host: str, port: int, **kwargs: object) -> list[tuple[object, ...]]:
        if host == "unresolvable.example.com":
            raise socket.gaierror("no such host")
        if host == "mixed.example.com":
            return [(2, 1, 6, "", ("93.184.216.34", port)), (2, 1, 6, "", ("192.168.1.9", port))]
        return [(2, 1, 6, "", (PRIVATE_NAMES.get(host, "93.184.216.34"), port))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)


@pytest.mark.parametrize("module", [render, browser_session])
@pytest.mark.parametrize(
    ("url", "method", "kind", "allowed"),
    [
        (FONTS, "GET", "stylesheet", True),
        (IMAGE, "GET", "image", True),
        ("https://fonts.gstatic.com/s/bungee.woff2", "GET", "font", True),
        ("https://cdn.example.com/app.js", "GET", "script", False),
        ("https://api.example.com/data", "GET", "fetch", False),
        (IMAGE, "POST", "image", False),
        ("http://via.placeholder.com/a.png", "GET", "image", False),
        ("https://127.0.0.1:8000/harness/config", "GET", "image", False),
        ("https://[::1]/a.png", "GET", "image", False),
        ("https://192.168.0.10/a.png", "GET", "image", False),
        ("https://localhost/a.png", "GET", "image", False),
        ("https://printer.local/a.png", "GET", "image", False),
        ("https://db.internal/a.png", "GET", "image", False),
        ("https://intranet.example.com/a.png", "GET", "image", False),  # resolves to 10.0.0.5
        ("https://loopback.example.com/a.png", "GET", "image", False),  # resolves to 127.0.0.1
        ("https://mixed.example.com/a.png", "GET", "image", False),  # one private address is enough
        ("https://unresolvable.example.com/a.png", "GET", "image", False),
    ],
)
def test_only_public_https_images_fonts_and_css_leave(
    module: object, url: str, method: str, kind: str, allowed: bool
) -> None:
    assert module.allow_external(url, method, kind) is allowed  # type: ignore[attr-defined]


def test_the_preview_policy_allows_https_for_looks_but_not_for_code_or_requests() -> None:
    policy = artifacts.POLICY
    for directive in ("style-src", "img-src", "font-src"):
        rule = next(p for p in policy.split(";") if p.strip().startswith(directive))
        assert "https:" in rule
    assert "script-src 'unsafe-inline' {root};" in policy
    assert "connect-src {root};" in policy
    assert "default-src 'none'" in policy and "unsafe-eval" not in policy

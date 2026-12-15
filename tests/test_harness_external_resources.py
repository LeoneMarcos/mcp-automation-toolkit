"""Images, fonts and CSS from public https hosts are allowed; scripts and the network are not."""

import pytest

from issue_brief.harness import artifacts, browser_session, render

FONTS = "https://fonts.googleapis.com/css2?family=Bungee"
IMAGE = "https://via.placeholder.com/300x300"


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

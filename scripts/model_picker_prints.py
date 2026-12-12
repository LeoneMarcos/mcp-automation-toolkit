"""Development only: screenshots of the model picker listing every installed model, in PT and EN.

Needs the visual extra and its Chromium:
    uv run --locked --extra visual python scripts/model_picker_prints.py [output folder]

Plays Ollama with two installed models (gemma4:e4b and qwen3.5:9b), opens a mission that waits for
plan approval on gemma4:e4b, opens the picker and photographs it with the message box under it.
Runs on a temporary home; nothing else on the machine is touched.
"""

import sys
import tempfile
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_harness_flow import LONG  # noqa: E402
from test_harness_model_picker import (  # noqa: E402
    BOTH,
    GEMMA,
    LISTED,
    call,
    fake_ollama,
    recording_factory,
    server,
    settings,
    wait_for,
)

from issue_brief.harness.mission import Harness  # noqa: E402


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "docs" / "prints"
    out.mkdir(parents=True, exist_ok=True)
    home = Path(tempfile.mkdtemp(prefix="harness-prints-"))
    with fake_ollama(BOTH) as ollama:
        harness = Harness(settings(home, ollama), llm_factory=recording_factory([]))
        with server(harness) as base:
            mid = call(
                base,
                "POST",
                "/harness/missions",
                {"mission": LONG, "backend": "ollama", "model": GEMMA, "effort": "medium"},
            )["id"]
            wait_for(lambda: call(base, "GET", f"/harness/missions/{mid}")["pending"], "plan")
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                for lang, suffix in (("pt-BR", "pt"), ("en", "en")):
                    page = browser.new_page(viewport={"width": 1100, "height": 1000})
                    page.add_init_script(f"localStorage.setItem('harness-language', '{lang}')")
                    page.goto(f"{base}/?mission={mid}")
                    page.wait_for_function("() => !document.getElementById('modelChip').disabled")
                    page.locator("#modelChip").click()
                    page.wait_for_function(LISTED, arg=len(BOTH))
                    time.sleep(0.3)  # let the popover settle
                    pop = page.locator("#modelPop").bounding_box()
                    box = page.locator("#composer").bounding_box()
                    assert pop and box
                    top, left = max(0, pop["y"] - 12), min(pop["x"], box["x"]) - 12
                    right = max(pop["x"] + pop["width"], box["x"] + box["width"]) + 12
                    bottom = box["y"] + box["height"] + 12
                    page.screenshot(
                        path=str(out / f"7-seletor-lista-todos-os-modelos-{suffix}.png"),
                        clip={"x": left, "y": top, "width": right - left, "height": bottom - top},
                    )
                    page.close()
                browser.close()
    print("Prints saved in", out)


if __name__ == "__main__":
    main()

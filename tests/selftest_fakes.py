"""A stand-in for the browser subprocess, for tests that run without Playwright."""

import base64
from typing import Any

PNG = b"\x89PNG\r\n\x1a\n"


class FakeBrowser:
    """Answers the browser_session.py protocol with fixed facts.

    `survey` is what the page shows when opened; `changes` is how much of the page each
    screenshot after the first reports as changed (the last value repeats).
    """

    def __init__(
        self,
        survey: dict[str, Any] | None = None,
        changes: tuple[float, ...] = (0.2,),
        console: tuple[str, ...] = (),
    ) -> None:
        self.survey = survey or {
            "title": "Page",
            "buttons": [],
            "inputs": 0,
            "canvas": None,
            "keys": False,
            "gamepad": False,
        }
        self.changes, self.console = list(changes), list(console)
        self.commands: list[dict[str, Any]] = []
        self.shots = 0
        self.closed = False

    def request(self, command: dict[str, Any], timeout: float) -> dict[str, Any]:
        self.commands.append(command)
        op = command["op"]
        reply: dict[str, Any] = {"ok": True, "console": self.console[:1]}
        self.console = self.console[1:]
        if op == "open":
            reply |= {"survey": self.survey, "text": "Hello"}
        elif op == "screenshot":
            self.shots += 1
            change = None
            if self.shots > 1:
                page = self.changes[min(self.shots - 2, len(self.changes) - 1)]
                change = {"page": page, "canvas": page if self.survey.get("canvas") else None}
            reply |= {"image": base64.b64encode(PNG + b"shot").decode(), "change": change}
            reply["text"] = "Hello"
        elif op == "click":
            reply["clicked"] = command["target"]
        elif op == "type":
            reply["typed"] = len(command["text"])
        elif op == "gamepad_connect":
            reply["already"] = False
        elif op == "gamepad":
            reply["polled"] = True
        elif op == "dom":
            reply["elements"] = []
        return reply

    def close(self) -> None:
        self.closed = True

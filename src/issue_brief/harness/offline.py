"""Deterministic stand-in model for tests, evals and a first run with no model installed.

It plans one fixed mission shape (an issue brief) and executes it with real tools, so the whole
harness, the workspace boundary and the evidence gate are exercised without any LLM.
"""

import json
import re
from collections.abc import Sequence

from pydantic import BaseModel

from ..domain import Issue, Report
from ..model import OfflineModel
from .config import Effort
from .llm import ChatMessage, Reply, ToolCall, Usage
from .models import PlanDraft, ScopeAssessment
from .selftest import SELF_TEST

PORTUGUESE = re.compile(r"\b(uma?|de|do|da|com|para|jogo|crie|página|não|que|em)\b", re.I)
STEPS = (
    "Confirm impact and reproduce using a minimal local fixture.",
    "Verify the reported behavior and add a regression test.",
    "Clarify scope and expected behavior before implementation.",
)


def payload(message: ChatMessage) -> str:
    """A tool result without the resource line the executor appends to it."""
    return message.content.split("\n\n[resources]")[0]


def said(name: str, args: dict[str, object], index: int, pt: bool) -> str:
    """What the scripted tester says it did, in the mission's language."""
    words = {
        "browser_open": ("Abri {path} no Chromium", "Opened {path} in Chromium"),
        "browser_click": ("Cliquei na página para começar", "Clicked the page to start"),
        "browser_keys": (
            "Pressionei Enter, Espaço e as setas",
            "Pressed Enter, Space and the arrows",
        ),
        "gamepad_connect": ("Conectei o gamepad virtual", "Connected the virtual gamepad"),
        "gamepad_input": (
            "Segurei Start e A e empurrei o analógico para a direita",
            "Held Start and A and pushed the stick to the right",
        ),
        "browser_wait": ("Esperei a página reagir", "Waited for the page to react"),
        "list_files": ("Listei os arquivos entregues", "Listed the delivered files"),
    }
    if name == "browser_screenshot":
        first = ("Capturei a tela inicial", "Took the first screenshot")
        later = ("Capturei a tela depois dos controles", "Took a screenshot after the controls")
        pair = first if index <= 1 else later
    else:
        pair = words.get(name, (name, name))
    return pair[0 if pt else 1].replace("{path}", str(args.get("path", "")))


def seen(name: str, text: str, pt: bool) -> list[str]:
    """What the scripted tester says it observed, read from the harness's literal feedback."""
    out: list[tuple[str, str]] = []
    canvas = re.search(r"Main canvas: (\d+x\d+)", text)
    if name == "browser_open":
        if canvas:
            size = canvas[1]
            out.append(
                (f"A página abriu com um canvas de {size}", f"The page opened with a {size} canvas")
            )
        elif text.startswith("Opened"):
            out.append(("A página abriu", "The page opened"))
        if "Uses the Gamepad API: yes" in text:
            out.append(("O jogo usa a Gamepad API", "The game uses the Gamepad API"))
    moved = re.search(r"([\d.]+)% of the page changed \(([\d.]+)% of the main canvas\)", text)
    if moved:
        page, area = moved[1], moved[2]
        out.append(
            (
                f"Depois dos controles, {page}% da página mudou ({area}% do canvas)",
                f"After the controls, {page}% of the page changed ({area}% of the canvas)",
            )
        )
    if name == "gamepad_input":
        if "The page read the gamepad." in text:
            out.append(("A página leu o gamepad", "The page read the gamepad"))
        else:
            out.append(("A página não leu o gamepad", "The page did not read the gamepad"))
    errors = text.split("Console errors since the last action:", 1)
    if len(errors) > 1:
        first = errors[1].strip().split("\n")[0][:200]
        out.append((f"O console mostrou: {first}", f"The console showed: {first}"))
    if name == "list_files":
        out.append(("Os arquivos da entrega existem", "The delivered files exist"))
    return [pair[0 if pt else 1] for pair in out]


def tokens_of(messages: Sequence[ChatMessage], reply: ChatMessage) -> Usage:
    sent = sum(len(m.content) for m in messages)
    return Usage(prompt_tokens=sent // 4, completion_tokens=len(reply.content) // 4, seconds=0.0)


def in_self_test(messages: Sequence[ChatMessage]) -> bool:
    return any(m.role == "user" and SELF_TEST in m.content for m in messages)


class OfflineLLM:
    backend = "offline"
    model = "deterministic"

    async def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: list[dict[str, object]] | None = None,
        schema: type[BaseModel] | None = None,
        effort: Effort = "medium",
    ) -> Reply:
        if schema is ScopeAssessment:
            message = ChatMessage(role="assistant", content=self.scope(messages).model_dump_json())
        elif schema is PlanDraft:
            message = ChatMessage(role="assistant", content=self.plan().model_dump_json())
        elif in_self_test(messages):
            message = self.verify(messages)
        else:
            message = self.execute(messages)
        return Reply(message=message, usage=tokens_of(messages, message))

    @staticmethod
    def scope(messages: Sequence[ChatMessage]) -> ScopeAssessment:
        text = messages[-1].content
        mission = text.split("Mission:\n", 1)[-1].split("\n\nClarifications", 1)[0].strip()
        answered = "Clarifications:" in text
        if len(mission.split()) < 5 and not answered:
            return ScopeAssessment.model_validate(
                {
                    "closed": False,
                    "summary": "The mission is too short to plan.",
                    "questions": [
                        {
                            "id": "deliverable",
                            "text": "What should the finished result be?",
                            "options": [
                                "A prioritised brief of the open issues",
                                "A short written summary",
                                "Something else (describe it)",
                            ],
                        }
                    ],
                }
            )
        return ScopeAssessment.model_validate(
            {
                "closed": True,
                "summary": "A prioritised brief of the open issues, as report.json and brief.md.",
                "assumptions": ["The issue snapshot is the only source of issues."],
            }
        )

    @staticmethod
    def plan() -> PlanDraft:
        return PlanDraft.model_validate(
            {
                "goal": "Produce a prioritised, evidence-backed brief of the open issues.",
                "tasks": [
                    {
                        "title": "Read the backlog",
                        "objective": "Read the open issues so recommendations rest on their text.",
                        "why": "Evidence must come from issues that were actually read.",
                        "subtasks": ["List open issues", "Read each candidate"],
                        "done_when": ["Every candidate issue body has been read"],
                        "expected_tool_calls": 6,
                    },
                    {
                        "title": "Write the report",
                        "objective": "Save up to three recommendations in report.json.",
                        "why": "The report is the checkable deliverable.",
                        "subtasks": ["Rank by impact", "Quote evidence"],
                        "done_when": ["report.json exists with cited evidence"],
                        "expected_tool_calls": 8,
                    },
                    {
                        "title": "Write the brief",
                        "objective": "Summarise report.json for a human in brief.md.",
                        "why": "People read the brief, not the JSON.",
                        "subtasks": [],
                        "done_when": ["brief.md lists every recommendation"],
                        "expected_tool_calls": 2,
                    },
                ],
                "criteria": [
                    {
                        "kind": "report_valid",
                        "description": "report.json has cited, verifiable recommendations",
                        "path": "report.json",
                    },
                    {
                        "kind": "file_exists",
                        "description": "brief.md was written",
                        "path": "brief.md",
                    },
                    {
                        "kind": "file_contains",
                        "description": "brief.md has a heading",
                        "path": "brief.md",
                        "text": "# Issue brief",
                    },
                ],
            }
        )

    @staticmethod
    def verify(messages: Sequence[ChatMessage]) -> ChatMessage:
        """The self-test: open, look, use the controls (keys, click, gamepad), look again, and
        conclude from what changed. A scripted stand-in for the model's own judgement."""
        start = max(i for i, m in enumerate(messages) if SELF_TEST in m.content)
        prompt = messages[start].content
        results = [m for m in messages[start:] if m.role == "tool"]
        system = next((m.content for m in messages if m.role == "system"), "")
        mission = system.split("Mission: ", 1)[-1].split("\n", 1)[0]
        pt = bool(PORTUGUESE.search(mission))
        entry = re.search(r"open (\S+) with browser_open", prompt)
        if entry is None:
            script: list[tuple[str, dict[str, object]]] = [("list_files", {})]
        else:
            script = [("browser_open", {"path": entry[1]}), ("browser_screenshot", {})]
            opened = payload(results[0]) if results else ""
            if "use its controls" in prompt or re.search(
                r"Buttons: (?!none)|Main canvas: (?!none)|Listens to keys: yes", opened
            ):
                script += [
                    ("browser_click", {"target": "page"}),
                    ("browser_keys", {"keys": "Enter Space ArrowLeft ArrowRight ArrowDown"}),
                ]
            if "gamepad_connect" in prompt.split("It must at least:", 1)[-1] or (
                "Gamepad API: yes" in opened
            ):
                script += [
                    ("gamepad_connect", {}),
                    ("gamepad_input", {"buttons": "start a", "axes": {"left_x": 1}}),
                ]
            if len(script) > 2:
                script += [("browser_wait", {"ms": 600}), ("browser_screenshot", {})]
        if len(results) < len(script):
            name, arguments = script[len(results)]
            tool = ToolCall(id=f"call_{len(results)}", name=name, arguments=arguments)
            return ChatMessage(role="assistant", tool_calls=[tool])
        tested = [said(name, args, i, pt) for i, (name, args) in enumerate(script)]
        observed = [line for m in results for line in seen(m.name or "", payload(m), pt)]
        last = payload(results[-1]) if results else ""
        moved = re.search(r"([\d.]+)% of the page changed", last)
        broken = any(
            not m.content.startswith(
                ("Opened", "Screenshot", "Clicked", "Pressed", "The virtual", "Held", "Waited")
            )
            and (m.name or "").startswith(("browser", "gamepad"))
            for m in results
        )
        works = not broken and (len(script) <= 2 or bool(moved and float(moved[1]) > 0))
        if works:
            diagnosis = ""
        elif pt:
            diagnosis = (
                "Não funciona: a tela não mudou depois dos controles. Verificar se o laço do "
                "jogo continua rodando e se as teclas e o gamepad alteram o estado."
            )
        else:
            diagnosis = (
                "Does not work: the screen did not change after the controls. Check that the "
                "game loop keeps running and that keys and gamepad change the state."
            )
        report = {"tested": tested, "observed": observed, "works": works, "diagnosis": diagnosis}
        return ChatMessage(role="assistant", content=json.dumps(report, ensure_ascii=False))

    @staticmethod
    def execute(messages: Sequence[ChatMessage]) -> ChatMessage:
        task = next(
            (re.match(r"Task (\d+) of", m.content) for m in reversed(messages) if m.role == "user"),
            None,
        )
        number = int(task[1]) if task else 0
        if in_self_test(messages):
            return OfflineLLM.verify(messages)
        results = [m for m in messages if m.role == "tool"]

        def call(name: str, **arguments: object) -> ChatMessage:
            tool = ToolCall(id=f"call_{len(results)}", name=name, arguments=arguments)
            return ChatMessage(role="assistant", tool_calls=[tool])

        def done(text: str) -> ChatMessage:
            return ChatMessage(role="assistant", content=text)

        if number == 0 or number > 3:
            return done("Nothing to repair offline.")
        if number == 3:
            if not results:
                return call("read_file", path="report.json")
            if len(results) == 1:
                report = Report.model_validate_json(payload(results[0]))
                lines = ["# Issue brief", ""]
                lines += [
                    f"- #{c.issue_id} ({c.priority}): {c.summary}" for c in report.recommendations
                ]
                return call("write_file", path="brief.md", content="\n".join(lines) + "\n")
            return done(
                json.dumps(
                    {
                        "built": "Ranked open issues and wrote an evidence-backed brief.",
                        "usage": "Read brief.md or open report.json for the data.",
                        "notes": "Based only on the supplied issue snapshot.",
                    }
                )
            )
        if not results:
            return call("list_issues")
        entries = json.loads(payload(results[0]))["issues"]
        ids = [
            e["id"]
            for e in sorted(entries, key=lambda e: (OfflineModel.rank(e["labels"]), e["id"]))
        ][:9]
        if len(results) == 1:
            calls = [
                ToolCall(id=f"call_{n}", name="get_issue", arguments={"issue_id": i})
                for n, i in enumerate(ids)
            ]
            return ChatMessage(role="assistant", tool_calls=calls)
        if number == 1:
            return done(f"Read {len(results) - 1} issues.")
        if len(results) == 1 + len(ids):
            issues = [Issue.model_validate_json(payload(m)) for m in results[1:]]
            ranked = sorted(issues, key=lambda i: (OfflineModel.rank(i.labels), i.id))[:3]
            cards = [
                {
                    "issue_id": i.id,
                    "priority": ("high", "normal", "low")[OfflineModel.rank(i.labels)],
                    "summary": i.title,
                    "evidence": i.body[:180],
                    "next_step": STEPS[OfflineModel.rank(i.labels)],
                }
                for i in ranked
            ]
            report = Report.model_validate({"recommendations": cards})
            return call("write_file", path="report.json", content=report.model_dump_json(indent=2))
        return done("Wrote report.json.")

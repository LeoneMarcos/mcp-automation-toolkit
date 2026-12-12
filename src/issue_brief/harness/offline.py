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
from .models import JudgeVerdicts, PlanDraft, ScopeAssessment

STEPS = (
    "Confirm impact and reproduce using a minimal local fixture.",
    "Verify the reported behavior and add a regression test.",
    "Clarify scope and expected behavior before implementation.",
)


def payload(message: ChatMessage) -> str:
    """A tool result without the resource line the executor appends to it."""
    return message.content.split("\n\n[resources]")[0]


def tokens_of(messages: Sequence[ChatMessage], reply: ChatMessage) -> Usage:
    sent = sum(len(m.content) for m in messages)
    return Usage(prompt_tokens=sent // 4, completion_tokens=len(reply.content) // 4, seconds=0.0)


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
        elif schema is JudgeVerdicts:
            message = ChatMessage(role="assistant", content=self.judge(messages))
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
    def judge(messages: Sequence[ChatMessage]) -> str:
        ids = re.findall(r"^\[([a-z0-9_-]+)\]", messages[-1].content, flags=re.M)
        verdicts = [{"id": i, "passed": True, "reason": "Offline judge accepts."} for i in ids]
        return JudgeVerdicts.model_validate({"verdicts": verdicts}).model_dump_json()

    @staticmethod
    def execute(messages: Sequence[ChatMessage]) -> ChatMessage:
        task = next(
            (re.match(r"Task (\d+) of", m.content) for m in reversed(messages) if m.role == "user"),
            None,
        )
        number = int(task[1]) if task else 0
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

"""Validation: mechanical gates with literal feedback, then the executor's own self-test.

These run without Playwright: a fake stands in for the browser process, and a scripted model
stands in for the executor, so the harness's part (what it requires, what it lets through,
what it sends back) is what is tested. tests/test_harness_interaction.py runs the real browser.
"""

import asyncio
import json
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from pydantic import BaseModel
from selftest_fakes import PNG, FakeBrowser
from test_harness_flow import approve, call, drive, open_mission

from issue_brief.harness import artifacts, models, selftest, validator
from issue_brief.harness.config import Effort
from issue_brief.harness.executor import correction_steps, repair_prompt
from issue_brief.harness.llm import ChatMessage, Reply, Usage
from issue_brief.harness.mission import Harness
from issue_brief.harness.models import (
    Mission,
    PlanDraft,
    SelfTestRecord,
    SessionStep,
    ValidationResult,
    VerificationReport,
)
from issue_brief.harness.offline import OfflineLLM, in_self_test
from issue_brief.harness.workspace import Workspace

MISSION = "Crie um jogo de sobrevivência infinita em pixel art, jogável com gamepad, em index.html"
GAME = """<!doctype html><title>Sobrevivência</title><canvas width="320" height="240"></canvas>
<button id="start">Jogar</button><script src="game.js"></script>"""
SCRIPT = "addEventListener('gamepadconnected', () => {});\n"
JUDGED = "O jogador anda com o direcional do gamepad e a tela reage"
DIAGNOSIS = "Não funciona: o eixo left_x não move o jogador; game.js lê axes[1] em vez de axes[0]."

Act = Callable[[Sequence[ChatMessage]], ChatMessage]


def game_plan(goal: str = "Um jogo de sobrevivência jogável com gamepad") -> PlanDraft:
    return PlanDraft.model_validate(
        {
            "goal": goal,
            "tasks": [{"title": "Construir", "objective": "index.html"}],
            "extra_criteria": [
                {"kind": "file_exists", "path": "index.html", "description": "Página"},
                {"kind": "judged", "description": JUDGED if "gamepad" in goal else goal},
            ],
        }
    )


def reply(text: object) -> ChatMessage:
    content = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
    return ChatMessage(role="assistant", content=content)


def report(works: bool, diagnosis: str = "") -> ChatMessage:
    return reply(
        {
            "tested": ["abri a página", "usei o gamepad"],
            "observed": ["a tela mudou" if works else "o jogador não andou"],
            "works": works,
            "diagnosis": diagnosis,
        }
    )


def session(*, gamepad: bool = True) -> list[tuple[str, dict[str, object]]]:
    steps: list[tuple[str, dict[str, object]]] = [
        ("browser_open", {"path": "index.html"}),
        ("browser_screenshot", {}),
        ("browser_click", {"target": "Jogar"}),
    ]
    if gamepad:
        steps += [
            ("gamepad_connect", {}),
            ("gamepad_input", {"buttons": "a", "axes": {"left_x": 1}}),
        ]
    return [*steps, ("browser_screenshot", {})]


def scripted(steps: list[tuple[str, dict[str, object]]], then: ChatMessage) -> Act:
    """A self-test that makes `steps`, one per reply, then answers `then`."""

    def act(messages: Sequence[ChatMessage]) -> ChatMessage:
        start = max(i for i, m in enumerate(messages) if selftest.SELF_TEST in m.content)
        done = sum(1 for m in messages[start:] if m.role == "tool")
        if done < len(steps):
            return call(steps[done][0], **steps[done][1])
        return then

    return act


class Executor(OfflineLLM):
    """Plans the game, builds it with real tools and tests it with a scripted self-test."""

    backend, model = "offline", "scripted-game"

    def __init__(
        self, verify: Act, build: dict[str, str] | None = None, plan: PlanDraft | None = None
    ) -> None:
        self.verify_with, self.schemas = verify, []  # type: ignore[var-annotated]
        self.draft = plan or game_plan()
        self.files = build or {"index.html": GAME, "game.js": SCRIPT}
        self.self_tests: list[list[ChatMessage]] = []
        self.repairs: list[str] = []

    async def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: list[dict[str, object]] | None = None,
        schema: type[BaseModel] | None = None,
        effort: Effort = "medium",
    ) -> Reply:
        self.schemas.append(schema)
        if schema is PlanDraft:
            message = reply(self.draft.model_dump_json())
        elif schema is not None:
            return await super().chat(messages, tools=tools, schema=schema, effort=effort)
        elif in_self_test(messages):
            self.self_tests.append(list(messages))
            message = self.verify_with(messages)
        else:
            message = self.build(messages)
        return Reply(message=message, usage=Usage(prompt_tokens=40, completion_tokens=10))

    def build(self, messages: Sequence[ChatMessage]) -> ChatMessage:
        prompt = messages[1].content
        written = sum(1 for m in messages if m.role == "tool")
        if prompt.startswith("Task 0"):
            if not written:
                self.repairs.append(prompt)
                return call("write_file", path="game.js", content=SCRIPT + "// fixed\n")
            return reply("corrigido")
        names = list(self.files)
        if written < len(names):
            name = names[written]
            return call("write_file", path=name, content=self.files[name])
        return reply({"built": "O jogo", "usage": "Abra index.html", "notes": "Gamepad"})


def run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    llm: Executor,
    browser: FakeBrowser,
    text: str = MISSION,
) -> tuple[Mission, Harness]:
    monkeypatch.setattr(artifacts, "render", lambda data: (PNG, []))
    monkeypatch.setattr(selftest, "start_browser", lambda: browser)
    out: list[Mission] = []

    async def scenario(h: Harness) -> None:
        out.append(await approve(h, await open_mission(h, text)))

    harness = drive(tmp_path, scenario, llm=llm, issues=None)
    return out[0], harness


GAME_PAGE = {
    "title": "Sobrevivência",
    "buttons": ["Jogar"],
    "inputs": 0,
    "canvas": [0, 0, 320, 240],
    "keys": False,
    "gamepad": True,
}


# -- (a) no recorded self-test, no conclusion -----------------------------------------------------
def test_an_interactive_artifact_without_a_recorded_self_test_cannot_conclude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def verify(messages: Sequence[ChatMessage]) -> ChatMessage:
        blocked = [m for m in messages if m.role == "user" and "cannot accept" in m.content]
        if not blocked:
            return report(True)  # "it works", with no session at all
        if len(blocked) == 1:  # it only looked at the page: still no interaction, no gamepad
            return scripted(session()[:2], report(True))(messages)
        return scripted(session(), report(True))(messages)  # the same session, carried on

    llm = Executor(verify)
    mission, h = run(tmp_path, monkeypatch, llm, FakeBrowser(GAME_PAGE))
    assert mission.phase == "done", mission.error
    blocked = [e.data["gaps"] for e in h.store.events(mission.id) if e.kind == "selftest_blocked"]
    assert blocked[0] == ["not_opened"]
    assert "no_interaction" in blocked[1] and "no_gamepad" in blocked[1]
    gap = next(
        m.content for m in llm.self_tests[-1] if m.role == "user" and "cannot accept" in m.content
    )
    assert "you never opened index.html with browser_open" in gap  # literal, actionable
    [verdict] = mission.validations
    record = verdict.selftest
    assert record and record.report and record.report.works
    assert [s.tool for s in record.steps] == [name for name, _ in session()]
    assert set(record.needs) == {"interaction", "gamepad"}
    assert record.blocked[0] == "not_opened" and "no_gamepad" in record.blocked
    shots = sorted(p.name for p in h.store.memory_path(mission.id).glob("selftest-1-*.png"))
    assert shots == ["selftest-1-1.png", "selftest-1-2.png"]


def test_evidence_gaps_are_mechanical() -> None:
    record = SelfTestRecord(entry="index.html", browser="used", needs=["interaction"])
    tester = selftest.SelfTest(Workspace.__new__(Workspace), Path("."), 1, "index.html", [])
    tester.record = record
    works = VerificationReport(works=True)
    assert tester.gaps(works) == ["not_opened"]
    record.steps = [SessionStep(n=1, tool="browser_open", args="index.html")]
    assert tester.gaps(None) == ["no_screenshot", "no_interaction", "no_report"]
    record.steps += [
        SessionStep(n=2, tool="browser_screenshot", shot=1),
        SessionStep(n=3, tool="browser_keys", args="keys=Space"),
    ]
    assert tester.gaps(works) == ["no_screenshot_after_interaction"]
    record.steps.append(SessionStep(n=4, tool="browser_screenshot", shot=2))
    assert tester.gaps(works) == []
    assert tester.gaps(VerificationReport(works=False, diagnosis="x")) == []  # any conclusion
    record.steps[2].ok = False  # a failed action is not evidence
    assert tester.gaps(works) == ["no_interaction"]


def test_the_report_is_read_leniently() -> None:
    parsed = selftest.parse_report(
        'Pronto.\n```json\n{"testei": "abri", "observei": ["nada"], "funciona": "não", '
        '"diagnóstico": "o laço para"}\n```'
    )
    assert parsed and parsed.tested == ["abri"] and not parsed.works
    assert parsed.diagnosis == "o laço para"
    assert selftest.parse_report("acho que funciona") is None


# -- (b) the model's own diagnosis becomes the correction plan ------------------------------------
def test_a_not_working_report_becomes_the_correction_plan_in_the_models_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def verify(messages: Sequence[ChatMessage]) -> ChatMessage:
        assert sum(1 for m in messages if selftest.SELF_TEST in m.content) == 1  # fresh session
        then = report(True) if llm.repairs else report(False, DIAGNOSIS)
        return scripted(session(), then)(messages)

    llm = Executor(verify)
    mission, h = run(tmp_path, monkeypatch, llm, FakeBrowser(GAME_PAGE))
    assert mission.phase == "done", mission.error
    first, second = mission.validations
    assert not first.passed and second.passed
    row = next(r for r in first.results if r.kind == "self_test")
    assert row.detail == DIAGNOSIS and not row.unverified
    [plan] = mission.corrections
    assert [s.check_kind for s in plan.steps] == ["self_test"]
    assert plan.steps[0].evidence == DIAGNOSIS
    [prompt] = llm.repairs
    assert "Your own self-test concluded that the work does not work yet" in prompt
    assert "Your diagnosis: " + DIAGNOSIS in prompt
    assert "You tested: abri a página; usei o gamepad" in prompt
    assert second.selftest and second.selftest.report and second.selftest.report.works
    events = [e.kind for e in h.store.events(mission.id)]
    assert events.count("selftest_start") == 2  # correction, then a new self-test


def test_repeated_diagnoses_count_as_no_progress() -> None:
    def failed(attempt: int, diagnosis: str) -> ValidationResult:
        record = SelfTestRecord(report=VerificationReport(works=False, diagnosis=diagnosis))
        row = selftest.result_row(record)
        return ValidationResult(attempt=attempt, passed=False, results=[row], selftest=record)

    history = [failed(1, "o laço para"), failed(2, "o laço ainda para, reescrito")]
    [step] = correction_steps(history)
    assert step.check_kind == "self_test" and step.repeated == 1 and step.strategy == "isolate"
    prompt = repair_prompt(history[-1], ["index.html"], repair=step)
    assert "Your diagnosis: o laço ainda para, reescrito" in prompt


# -- (c) syntax fails mechanically, with the literal error, without the model ---------------------
def test_a_syntax_error_fails_literally_and_skips_the_self_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = Executor(
        scripted(session(), report(True)),
        build={"index.html": GAME, "game.js": SCRIPT, "tools/level.py": "def level(:\n  pass\n"},
    )
    original = llm.build

    def build(messages: Sequence[ChatMessage]) -> ChatMessage:
        if messages[1].content.startswith("Task 0") and not any(m.role == "tool" for m in messages):
            llm.repairs.append(messages[1].content)
            return call("write_file", path="tools/level.py", content="def level():\n  pass\n")
        return original(messages)

    llm.build = build  # type: ignore[method-assign]
    mission, h = run(tmp_path, monkeypatch, llm, FakeBrowser(GAME_PAGE))
    assert mission.phase == "done", mission.error
    first, second = mission.validations
    static = next(r for r in first.results if r.description == "tools/level.py")
    assert not static.passed and static.detail == "1 · invalid syntax"  # line · error
    assert first.selftest is None and all(r.kind != "self_test" for r in first.results)
    assert second.selftest and len(llm.self_tests) == len(second.selftest.steps) + 1
    [repair] = llm.repairs
    assert "Mechanical check results, literal" in repair
    assert "tools/level.py : 1 · invalid syntax" in repair
    starts = [e.data for e in h.store.events(mission.id) if e.kind == "selftest_start"]
    assert [s["attempt"] for s in starts] == [2]  # the model never tested the broken attempt


# -- (d) a static artifact: loading and one screenshot are enough ---------------------------------
def test_a_static_page_needs_only_a_load_and_a_screenshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = "<!doctype html><title>Sobre</title><h1>Sobre nós</h1><p>Ferramentas pequenas.</p>"
    about = "Uma página estática sobre a empresa, em index.html"
    llm = Executor(
        scripted(session()[:2], report(True)), build={"index.html": page}, plan=game_plan(about)
    )
    mission, h = run(tmp_path, monkeypatch, llm, FakeBrowser(), text=about)
    assert mission.phase == "done", mission.error
    [verdict] = mission.validations
    assert verdict.selftest and verdict.selftest.needs == [] and not verdict.selftest.blocked
    assert [s.tool for s in verdict.selftest.steps] == ["browser_open", "browser_screenshot"]
    assert not [e for e in h.store.events(mission.id) if e.kind == "selftest_blocked"]


def test_without_a_browser_the_self_test_is_not_verified_and_the_mission_pauses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(data: bytes) -> tuple[bytes, list[str]]:
        raise OSError("no chromium")

    llm = Executor(scripted(session(), report(True)))
    monkeypatch.setattr(selftest, "start_browser", FakeBrowser)
    out: list[Mission] = []

    async def scenario(h: Harness) -> None:
        monkeypatch.setattr(artifacts, "render", unavailable)
        out.append(await approve(h, await open_mission(h, MISSION)))

    drive(tmp_path, scenario, llm=llm, issues=None)
    mission = out[0]
    assert mission.phase == "paused"
    assert not llm.self_tests  # the page could not load here, so nothing was tested
    [verdict] = mission.validations
    assert all(r.unverified for r in verdict.failures())


def test_a_browser_that_dies_mid_test_leaves_it_not_verified(tmp_path: Path) -> None:
    class Dying(FakeBrowser):
        def request(self, command: dict[str, object], timeout: float) -> dict[str, object]:
            if command["op"] == "click":
                raise selftest.BrowserUnavailable("the browser process ended")
            return super().request(command, timeout)  # type: ignore[arg-type]

    workspace = Workspace(tmp_path / "files")
    workspace.write("index.html", GAME)
    tester = selftest.SelfTest(workspace, tmp_path / "m", 1, "index.html", [], starter=Dying)

    async def go() -> list[str]:
        texts = []
        for name, args in session()[:3]:
            try:
                texts.append(await tester.call(name, args))
            except Exception as error:
                texts.append(f"Error: {error}")
        await tester.close()
        return texts

    texts = asyncio.run(go())
    assert "browser is unavailable" in texts[-1]
    row = selftest.result_row(tester.record)
    assert row.unverified and not row.passed


# -- (e) the external judge is gone from the validation path -------------------------------------
def test_judged_criteria_guide_the_self_test_and_are_never_graded_from_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = Executor(scripted(session(), report(True)))
    mission, h = run(tmp_path, monkeypatch, llm, FakeBrowser(GAME_PAGE))
    assert mission.phase == "done", mission.error
    assert not hasattr(validator, "judge") and not hasattr(models, "JudgeVerdicts")
    used = {s.__name__ for s in llm.schemas if s is not None}
    assert used <= {"ScopeAssessment", "PlanDraft", "Delivery"}, used
    [verdict] = mission.validations
    judged = next(c for c in mission.plan.criteria if c.kind == "judged") if mission.plan else None
    assert judged and all(r.id != judged.id for r in verdict.results)  # no outside verdict
    prompt = next(m.content for m in llm.self_tests[0] if selftest.SELF_TEST in m.content)
    assert f"[{judged.id}] {JUDGED}" in prompt  # the checklist that guides the model's test
    assert "Nobody grades it from outside" in prompt
    tools = {
        s["function"]["name"]  # type: ignore[index]
        for s in selftest.BROWSER_TOOLS
    }
    assert {"gamepad_connect", "gamepad_input", "browser_console", "browser_dom"} <= tools
    system = llm.self_tests[0][0].content
    assert "nobody grades it from outside" in system


def test_files_cannot_change_during_the_self_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sneaky = [("write_file", {"path": "index.html", "content": "ok"}), *session()]
    llm = Executor(scripted(sneaky, report(True)))
    mission, h = run(tmp_path, monkeypatch, llm, FakeBrowser(GAME_PAGE))
    assert mission.phase == "done"
    assert Workspace(h.workspace_dir(mission)).read("index.html") == GAME
    refused = next(m for m in llm.self_tests[-1] if m.role == "tool")
    assert "Files cannot change during the self-test" in refused.content

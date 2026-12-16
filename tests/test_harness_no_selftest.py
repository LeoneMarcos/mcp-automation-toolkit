"""The final check is the gates only: files, syntax, console errors and the first screen. The
executor testing its own page with browser tools is off unless HARNESS_SELF_TEST is set."""

from pathlib import Path

from test_harness_flow import approve, drive, open_mission

from issue_brief.harness.config import Settings
from issue_brief.harness.executor import system_prompt
from issue_brief.harness.mission import Harness
from issue_brief.harness.models import Judged, Mission, Plan
from issue_brief.harness.selftest import not_tested


def test_the_self_test_is_off_by_default_and_an_env_var_turns_it_on() -> None:
    assert Settings().self_test is False
    assert Settings.from_env({}).self_test is False
    assert Settings.from_env({"HARNESS_SELF_TEST": "1"}).self_test is True
    assert Settings.from_env({"HARNESS_SELF_TEST": "no"}).self_test is False


def test_a_judged_criterion_is_listed_as_not_tested_and_does_not_block() -> None:
    plan = Plan.model_construct(
        criteria=[Judged(id="c2", description="The arrows move the player", path="")]
    )
    (row,) = not_tested(plan)
    assert row.passed and row.unverified and row.kind == "judged"
    assert row.detail == "Not tested automatically."


def test_the_prompt_does_not_promise_a_browser_test_when_it_is_off() -> None:
    mission = Mission.model_construct(text="A game")
    plan = Plan.model_construct(
        entry_point="index.html", goal="g", assumptions=[], criteria=[], estimates=_estimates()
    )
    off = system_prompt(mission, plan, "", self_test=False)
    on = system_prompt(mission, plan, "", self_test=True)
    assert "virtual gamepad" not in off and "read your own code" in off
    assert "virtual gamepad" in on


def _estimates():  # type: ignore[no-untyped-def]
    from issue_brief.harness.models import Estimates

    return Estimates.model_construct(seconds=1, tokens=1, task_count=1)


def test_a_mission_finishes_on_the_gates_alone_with_no_self_test(tmp_path: Path) -> None:
    seen: list[Mission] = []

    async def scenario(h: Harness) -> None:
        mission = await approve(h, await open_mission(h))
        seen.append(mission)

    drive(tmp_path, scenario, self_test=False)
    final = seen[0]
    assert final.phase == "done" and final.validations
    last = final.validations[-1]
    assert last.passed and last.selftest is None
    assert all(r.kind != "self_test" for r in last.results)

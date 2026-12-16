"""Small models often name the file only in the description of a criterion (a real gemma4:e4b
failure: every plan retry ended in "needs 'path'" and the mission paused)."""

import pytest
from pydantic import ValidationError

from issue_brief.harness.models import CriterionDraft, PlanDraft
from issue_brief.harness.planner import criterion_from

ALLOWED = frozenset({"python"})


def plan_with(criteria: list[dict[str, str]]) -> PlanDraft:
    return PlanDraft.model_validate(
        {
            "goal": "A landing page",
            "tasks": [{"title": "Build", "objective": "Write it", "done_when": ["it exists"]}],
            "extra_criteria": criteria,
        }
    )


def test_a_file_name_in_the_description_becomes_the_path() -> None:
    draft = plan_with(
        [
            {"kind": "file_exists", "description": "index.html"},
            {"kind": "file_exists", "description": "O arquivo `css/style.css` existe."},
            {"kind": "file_contains", "description": "index.html tem o hero", "text": "hero"},
        ]
    )
    assert [c.path for c in draft.extra_criteria] == ["index.html", "css/style.css", "index.html"]
    built = criterion_from(draft.extra_criteria[0], 1, ALLOWED)
    assert built.path == "index.html"


def test_an_explicit_path_is_never_replaced() -> None:
    draft = CriterionDraft.model_validate(
        {"kind": "file_exists", "path": "site/index.html", "description": "index.html"}
    )
    assert draft.path == "site/index.html"


@pytest.mark.parametrize(
    "draft",
    [
        {"kind": "file_exists", "description": "A página principal existe"},
        {"kind": "file_contains", "description": "O hero fala do produto", "path": "index.html"},
        {"kind": "command_succeeds", "description": "Run a simple test that the game loads"},
        {"kind": "report_valid", "description": "The report is valid"},
    ],
)
def test_a_criterion_missing_a_key_becomes_a_judged_one_instead_of_failing_the_plan(
    draft: dict[str, str],
) -> None:
    built = criterion_from(CriterionDraft.model_validate(draft), 1, ALLOWED)
    assert built.kind == "judged" and built.description == draft["description"]


def test_unsafe_paths_and_forbidden_commands_are_still_refused() -> None:
    outside = CriterionDraft.model_validate(
        {"kind": "file_exists", "path": "../secrets.txt", "description": "x"}
    )
    with pytest.raises(ValueError):
        criterion_from(outside, 1, ALLOWED)
    forbidden = CriterionDraft.model_validate(
        {"kind": "command_succeeds", "command": "curl http://example.com", "description": "x"}
    )
    with pytest.raises(ValueError):
        criterion_from(forbidden, 1, ALLOWED)


def test_a_criterion_without_kind_still_fails_validation() -> None:
    with pytest.raises(ValidationError):
        CriterionDraft.model_validate({"description": "index.html"})


def test_model_written_criteria_and_done_when_are_dropped() -> None:
    draft = PlanDraft.model_validate(
        {
            "goal": "A game",
            "tasks": [{"title": "Build", "objective": "Write it", "done_when": ["dark #87CEEB"]}],
            "criteria": [{"kind": "judged", "description": "fundo escuro (#87CEEB)"}],
        }
    )
    assert draft.extra_criteria == []
    assert not hasattr(draft.tasks[0], "done_when")
    assert "criteria" not in PlanDraft.model_json_schema()["properties"]


def test_the_harness_checks_only_files_the_person_named() -> None:
    from issue_brief.harness.config import Settings
    from issue_brief.harness.meter import Calibration
    from issue_brief.harness.models import Mission
    from issue_brief.harness.planner import build_plan

    mission = Mission(
        id="m",
        text="Faça um Mario com index.html, style.css e game.js. Use Node.js ou vite.",
        created_at=0.0,
        backend="offline",
        model="m",
        effort="medium",
    )
    plan = build_plan(plan_with([]), mission, Settings(), Calibration())
    assert [c.path for c in plan.criteria] == ["index.html", "style.css", "game.js"]  # type: ignore[union-attr]
    assert all(c.kind == "file_exists" for c in plan.criteria)
    assert all(t.done_when == [] for t in plan.tasks)

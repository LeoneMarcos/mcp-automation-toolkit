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
            "criteria": criteria,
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
    assert [c.path for c in draft.criteria] == ["index.html", "css/style.css", "index.html"]
    built = criterion_from(draft.criteria[0], 1, ALLOWED)
    assert built.path == "index.html"


def test_an_explicit_path_is_never_replaced() -> None:
    draft = CriterionDraft.model_validate(
        {"kind": "file_exists", "path": "site/index.html", "description": "index.html"}
    )
    assert draft.path == "site/index.html"


def test_without_a_file_name_the_error_teaches_the_field() -> None:
    draft = CriterionDraft.model_validate(
        {"kind": "file_exists", "description": "A página principal existe"}
    )
    with pytest.raises(ValueError, match='needs the field "path"') as error:
        criterion_from(draft, 1, ALLOWED)
    assert '"path": "index.html"' in str(error.value)


def test_a_criterion_without_kind_still_fails_validation() -> None:
    with pytest.raises(ValidationError):
        CriterionDraft.model_validate({"description": "index.html"})

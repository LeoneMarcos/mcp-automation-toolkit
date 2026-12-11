"""Skills: short markdown notes the agent can load on demand. They say when and why, not how."""

import re
from functools import cache
from importlib import resources

from pydantic import BaseModel

HEADER = re.compile(r"\A---\nname: (?P<name>[a-z0-9-]+)\ndescription: (?P<desc>.+)\n---\n", re.S)


class Skill(BaseModel):
    name: str
    description: str
    body: str


@cache
def load_skills() -> dict[str, Skill]:
    found: dict[str, Skill] = {}
    for item in resources.files(__package__).joinpath("skills").iterdir():
        if not item.name.endswith(".md"):
            continue
        text = item.read_text(encoding="utf-8")
        match = HEADER.match(text)
        if match is None:
            raise ValueError(f"Skill {item.name} has no valid header.")
        found[match["name"]] = Skill(
            name=match["name"], description=match["desc"], body=text[match.end() :].strip()
        )
    return found


def catalogue(names: list[str] | None = None) -> str:
    skills = load_skills()
    return "\n".join(
        f"- {s.name}: {s.description}" for s in skills.values() if not names or s.name in names
    )

"""Durable mission state. Files today (state.json, events.jsonl, workspace/, memory/)."""

import json
import os
import re
import secrets
import shutil
import stat
import sys
import time
import unicodedata
from pathlib import Path
from typing import Protocol

from pydantic import Field

from ..domain import StrictModel
from .models import Mission

MISSION_ID = re.compile(r"^[a-f0-9]{12}$")


def folder_name(title: str, mission_id: str) -> str:
    """A readable folder name: the mission title as a slug, then the first 8 characters of its id
    (jogo-tetris-65e569f7). The suffix keeps names unique and ties the folder to its mission."""
    first = title.strip().splitlines()[0] if title.strip() else ""
    ascii_text = unicodedata.normalize("NFKD", first).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")[:40].strip("-")
    return f"{slug or 'missao'}-{mission_id[:8]}"


def owns_folder(workspace: Path, mission_id: str) -> bool:
    """True only for <something>/<name>/workspace where <name> is this mission's own folder: its
    bare id (older missions) or a slug ending in the id prefix. Nothing else is ever deleted."""
    name = workspace.parent.name
    return workspace.name == "workspace" and (
        name == mission_id or name.endswith("-" + mission_id[:8])
    )


def remove_tree(folder: Path) -> None:
    def unlock(function, path, _error):  # type: ignore[no-untyped-def]
        os.chmod(path, stat.S_IWRITE)  # read-only files, mostly on Windows
        function(path)

    if sys.version_info >= (3, 12):
        shutil.rmtree(folder, onexc=unlock)
    else:  # onexc arrived in 3.12
        shutil.rmtree(folder, onerror=unlock)


class LogEvent(StrictModel):
    n: int
    t: float
    kind: str
    data: dict[str, object] = Field(default_factory=dict)


class MissionStore(Protocol):
    def new_id(self) -> str: ...

    def save(self, mission: Mission) -> None: ...

    def load(self, mission_id: str) -> Mission | None: ...

    def all(self) -> list[Mission]: ...

    def delete(self, mission_id: str) -> None: ...

    def append(self, mission_id: str, kind: str, data: dict[str, object]) -> LogEvent: ...

    def events(self, mission_id: str, after: int = 0) -> list[LogEvent]: ...

    def workspace_path(self, mission_id: str) -> Path: ...

    def memory_path(self, mission_id: str) -> Path: ...


class FileMissionStore:
    def __init__(self, home: Path) -> None:
        self.root = (home / "missions").resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.counters: dict[str, int] = {}

    def delete(self, mission_id: str) -> None:
        # The default workspace shares this directory. Never recursively delete it.
        folder = self.folder(mission_id)
        for image in (folder / "memory").glob("validation-*.png"):
            image.unlink(missing_ok=True)
        for name in (
            "events.jsonl",
            "state.json.tmp",
            "memory/progress.md",
            "state.json",
        ):
            (folder / name).unlink(missing_ok=True)
        self.counters.pop(mission_id, None)
        for leftover in (folder / "memory", folder):  # empty folders only; never recursive
            try:
                leftover.rmdir()
            except OSError:
                pass

    def folder(self, mission_id: str) -> Path:
        if not MISSION_ID.match(mission_id):
            raise ValueError("Invalid mission id.")
        return self.root / mission_id

    def new_id(self) -> str:
        return secrets.token_hex(6)

    def save(self, mission: Mission) -> None:
        folder = self.folder(mission.id)
        folder.mkdir(parents=True, exist_ok=True)
        temporary = folder / "state.json.tmp"
        temporary.write_text(mission.model_dump_json(indent=2), encoding="utf-8")
        os.replace(temporary, folder / "state.json")  # atomic: a crash never leaves half a file

    def load(self, mission_id: str) -> Mission | None:
        try:
            path = self.folder(mission_id) / "state.json"
        except ValueError:
            return None
        if not path.is_file():
            return None
        return Mission.model_validate_json(path.read_text(encoding="utf-8"))

    def all(self) -> list[Mission]:
        found = [self.load(p.name) for p in self.root.iterdir() if MISSION_ID.match(p.name)]
        return sorted((m for m in found if m is not None), key=lambda m: m.created_at)

    def append(self, mission_id: str, kind: str, data: dict[str, object]) -> LogEvent:
        if mission_id not in self.counters:
            self.counters[mission_id] = len(self.events(mission_id))
        self.counters[mission_id] += 1
        event = LogEvent(n=self.counters[mission_id], t=time.time(), kind=kind, data=data)
        folder = self.folder(mission_id)
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / "events.jsonl").open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(event.model_dump_json() + "\n")
        return event

    def events(self, mission_id: str, after: int = 0) -> list[LogEvent]:
        path = self.folder(mission_id) / "events.jsonl"
        if not path.is_file():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
        parsed = (LogEvent.model_validate(json.loads(line)) for line in lines if line.strip())
        return [e for e in parsed if e.n > after]

    def workspace_path(self, mission_id: str) -> Path:
        return self.folder(mission_id) / "workspace"

    def memory_path(self, mission_id: str) -> Path:
        return self.folder(mission_id) / "memory"

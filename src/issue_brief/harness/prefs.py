"""Choices the person makes in the UI that must survive a restart. One small JSON file.

Today that is the base folder for mission workspaces. It lives beside the other harness files and
never touches the durable stores (SQLite or PostgreSQL), so existing installs keep working.
"""

import json
import logging
import os
import secrets
from pathlib import Path

log = logging.getLogger("issue_brief.harness.prefs")
MAX_PATH_CHARS = 500


class PreferenceError(ValueError):
    """The requested value cannot be used. The message says why, in words for the person."""


class Preferences:
    """`default_base` applies until the person picks another folder; a saved choice wins."""

    def __init__(self, home: Path, default_base: Path) -> None:
        self.home = home.resolve()
        self.file = self.home / "preferences.json"
        self.default_base = default_base.resolve()
        self.saved: Path | None = self.load()

    @property
    def base(self) -> Path:
        return self.saved if self.saved is not None else self.default_base

    @property
    def is_default(self) -> bool:
        return self.saved is None

    def load(self) -> Path | None:
        try:
            raw = json.loads(self.file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            log.warning("Ignoring unreadable %s; using the default folder.", self.file)
            return None
        value = raw.get("workspace_base") if isinstance(raw, dict) else None
        if not isinstance(value, str) or not value or len(value) > MAX_PATH_CHARS:
            return None
        path = Path(value)
        return path if path.is_absolute() else None

    def write(self, base: Path | None) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        temporary = self.file.with_name(f"preferences.{secrets.token_hex(4)}.tmp")
        payload = {} if base is None else {"workspace_base": str(base)}
        temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(temporary, self.file)  # atomic: a crash never leaves half a file

    def set_workspace_base(self, raw: str | None) -> Path:
        """Validate, create if needed, remember. `None` goes back to the default folder."""
        if raw is None or not raw.strip():
            self.write(None)
            self.saved = None
            self.default_base.mkdir(parents=True, exist_ok=True)
            return self.base
        path = self.check(raw)
        self.write(path)
        self.saved = None if path == self.default_base else path
        return self.base

    def check(self, raw: str) -> Path:
        text = raw.strip()
        if len(text) > MAX_PATH_CHARS:
            raise PreferenceError(f"O caminho passa de {MAX_PATH_CHARS} caracteres.")
        if any(ord(c) < 32 for c in text):
            raise PreferenceError("O caminho tem caracteres inválidos.")
        path = Path(text).expanduser()
        if not path.is_absolute():
            raise PreferenceError(
                "Informe o caminho completo, por exemplo C:\\Users\\voce\\missoes "
                "ou /home/voce/missoes."
            )
        path = path.resolve()
        if path.parent == path:
            raise PreferenceError("A raiz do disco não serve; escolha uma pasta dentro dele.")
        if path != self.default_base and (path == self.home or path.is_relative_to(self.home)):
            raise PreferenceError(
                "Essa pasta fica dentro da pasta interna do harness "
                f"({self.home}); escolha outra para não misturar com o estado dele."
            )
        if path.exists() and not path.is_dir():
            raise PreferenceError("Esse caminho é um arquivo, não uma pasta.")
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / f".harness-write-test-{secrets.token_hex(4)}"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except OSError as error:
            raise PreferenceError(
                f"Não consegui criar ou escrever nessa pasta: {error.strerror or error}."
            ) from None
        return path

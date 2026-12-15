"""The Groq API key, kept in the operating system's vault (on Windows, Credential Manager, which
encrypts it with the user's own DPAPI key). The key never goes to preferences.json, the database,
mission events, logs or `Settings`; `GROQ_API_KEY` is only the fallback where no vault exists."""

import os

import keyring
from keyring.errors import KeyringError

SERVICE = "my-harness"
ACCOUNT = "groq"
ENV_NAME = "GROQ_API_KEY"
MAX_KEY_LENGTH = 300


class VaultError(Exception):
    """A readable message, safe to show in the UI. It never carries the key."""


def get_key() -> str:
    """The saved key, else the environment variable, else an empty string."""
    try:
        saved = keyring.get_password(SERVICE, ACCOUNT)
    except KeyringError:
        saved = None
    return (saved or os.environ.get(ENV_NAME, "")).strip()


def has_stored_key() -> bool:
    try:
        return bool(keyring.get_password(SERVICE, ACCOUNT))
    except KeyringError:
        return False


def set_key(key: str) -> None:
    key = key.strip()
    if not key or len(key) > MAX_KEY_LENGTH or any(c.isspace() for c in key):
        raise VaultError("That does not look like an API key.")
    try:
        keyring.set_password(SERVICE, ACCOUNT, key)
    except KeyringError:
        raise VaultError(
            f"This computer has no secure vault available. Set {ENV_NAME} in the environment."
        ) from None


def delete_key() -> None:
    try:
        keyring.delete_password(SERVICE, ACCOUNT)
    except keyring.errors.PasswordDeleteError:
        pass  # nothing saved
    except KeyringError:
        raise VaultError("The secure vault could not remove the key.") from None

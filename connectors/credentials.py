"""
Credential storage for the sync connectors: the OS keychain through the optional `keyring` package, with
environment variables for headless machines and CI. Nothing is ever written to health.db, to a file in the
repository, or to any other plaintext file by this module.

Lookup order for (provider, key):
  1. the environment variable QS_<PROVIDER>_<KEY>, e.g. QS_OURA_TOKEN, QS_OURA_CLIENT_SECRET, QS_LISTEN_TOKEN
     (an explicit setting wins, so CI and one-off runs can override the keychain);
  2. the keychain entry service "quantified-self-mcp", username "<provider>:<key>".

Writing always goes to the keychain. Without the `keyring` package (pip install 'quantified-self-mcp[sync]'),
or with no usable keychain backend, or with a backend that stores secrets in a plaintext file, writing raises
CredentialError explaining how to use the environment variable instead.
"""

from __future__ import annotations

import os
import re
from typing import Any

SERVICE_NAME = "quantified-self-mcp"
INSTALL_HINT = "install it with: pip install 'quantified-self-mcp[sync]'"


class CredentialError(RuntimeError):
    """A credential could not be read or stored. The message never contains the secret itself."""


def env_var(provider: str, key: str = "token") -> str:
    """The environment variable consulted for (provider, key), e.g. ("oura", "token") -> QS_OURA_TOKEN."""
    return "QS_" + "_".join(re.sub(r"[^A-Za-z0-9]+", "_", part).strip("_").upper() for part in (provider, key))


def _username(provider: str, key: str) -> str:
    return f"{provider}:{key}"


def _backends(backend: Any) -> list[Any]:
    return list(getattr(backend, "backends", None) or [backend])  # keyring's ChainerBackend wraps several


def _is_plaintext_backend(backend: Any) -> bool:
    return any("plaintext" in type(b).__name__.lower() for b in _backends(backend))


def _is_unusable_backend(backend: Any) -> bool:
    """keyring's "fail" backend (no keychain found, e.g. headless Linux) raises on every call, and its "null"
    backend silently discards what it is given: neither can hold a credential."""
    return all(type(b).__module__.rsplit(".", 1)[-1] in ("fail", "null") for b in _backends(backend))


def _load_keyring() -> Any | None:
    """The keyring module with a usable, non-plaintext backend, or None when the package is not installed or
    no keychain is available. Tests replace this function with an in-memory backend."""
    try:
        import keyring  # type: ignore[import-not-found,import-untyped,unused-ignore]
    except ImportError:
        return None
    backend = keyring.get_keyring()
    if _is_unusable_backend(backend):
        return None
    if _is_plaintext_backend(backend):
        raise CredentialError(
            f"the keyring backend {type(backend).__name__} stores secrets in a plaintext file; refusing to use it. "
            "Configure an OS keychain backend, or use environment variables instead"
        )
    return keyring


def get_secret(provider: str, key: str = "token") -> str | None:
    """The secret for (provider, key) from the environment or the keychain, or None if neither has it."""
    value = os.environ.get(env_var(provider, key), "").strip()
    if value:
        return value
    keyring = _load_keyring()
    if keyring is None:
        return None
    try:
        stored = keyring.get_password(SERVICE_NAME, _username(provider, key))
    except Exception as exc:  # keyring.errors.KeyringError and backend-specific failures
        raise CredentialError(f"could not read from the OS keychain ({type(exc).__name__})") from None
    return stored or None


def credential_location(provider: str, key: str = "token") -> str | None:
    """Where get_secret would find the credential: "env", "keychain" or None. Never returns the credential itself,
    so callers may print it (e.g. `quantified-self-sync status`)."""
    if os.environ.get(env_var(provider, key), "").strip():
        return "env"
    try:
        keyring = _load_keyring()
        if keyring is not None and keyring.get_password(SERVICE_NAME, _username(provider, key)):
            return "keychain"
    except Exception:
        return None
    return None


def set_secret(provider: str, key: str, value: str) -> None:
    """Store a secret in the OS keychain. Raises CredentialError, with the environment-variable alternative, if
    there is no usable keychain."""
    if not value:
        raise CredentialError("refusing to store an empty secret")
    keyring = _load_keyring()
    if keyring is None:
        raise CredentialError(
            f"no usable OS keychain (the 'keyring' package is missing or found no backend; {INSTALL_HINT}). "
            f"Set {env_var(provider, key)} instead"
        )
    try:
        keyring.set_password(SERVICE_NAME, _username(provider, key), value)
    except Exception as exc:
        raise CredentialError(
            f"could not write to the OS keychain ({type(exc).__name__}); set {env_var(provider, key)} instead"
        ) from None


def delete_secret(provider: str, key: str = "token") -> bool:
    """Remove a keychain entry. Returns False when there was none or no keychain is available. Environment
    variables are the caller's to unset."""
    try:
        keyring = _load_keyring()
        if keyring is None or keyring.get_password(SERVICE_NAME, _username(provider, key)) is None:
            return False
        keyring.delete_password(SERVICE_NAME, _username(provider, key))
    except Exception:
        return False
    return True

"""Symmetric encryption for user Git credentials (plan 09)."""

from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet

from .config import settings as cfg


class SecretsError(RuntimeError):
    pass


def key_path() -> Path:
    path = Path(cfg.SECRETS_KEY_FILE)
    if not path.is_absolute():
        path = Path(cfg.DATA_DIR) / path
    return path


def _load_or_create_key() -> bytes:
    path = key_path()
    if path.exists():
        return path.read_bytes().strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    try:
        fd = os.open(str(path), flags, 0o600)
    except FileExistsError:
        return path.read_bytes().strip()
    try:
        os.write(fd, key)
    finally:
        os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return key


def _fernet() -> Fernet:
    key = _load_or_create_key()
    try:
        return Fernet(key)
    except Exception as exc:
        raise SecretsError("secrets-key is not a valid Fernet key") from exc


def encrypt(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt(token: str) -> str:
    return _fernet().decrypt(token.encode("ascii")).decode("utf-8")

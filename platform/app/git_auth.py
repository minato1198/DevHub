"""Validation and sync payload helpers for user Git credentials (plan 09)."""

from __future__ import annotations

import base64
import hashlib
import re

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa, ec, dsa

LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
MAX_CREDENTIALS_PER_USER = 20
DEFAULT_PAT_USERNAME = "x-access-token"


class ValidationError(ValueError):
    """User-facing validation failure that never contains a secret value."""


def normalize_host(raw: str) -> str:
    host = (raw or "").strip().lower()
    if host.endswith("."):
        host = host[:-1]
    if not host:
        raise ValidationError("ホスト名を入力してください (例: github.com)")
    if any(ch in host for ch in "/:@?#") or any(ch.isspace() for ch in host) or "\\" in host:
        raise ValidationError("ホスト名のみ入力してください (例: github.com。scheme・ポート・パスは不要です)")
    if ".." in host or host.startswith(".") or host.endswith("."):
        raise ValidationError("ホスト名の形式が不正です (例: github.com)")
    if len(host) > 253:
        raise ValidationError("ホスト名が長すぎます")
    labels = host.split(".")
    for label in labels:
        if not label or len(label) > 63 or not HOST_LABEL_RE.match(label):
            raise ValidationError("ホスト名の形式が不正です (例: github.com)")
    return host


def validate_pat(raw: str) -> str:
    value = raw or ""
    value = value.strip()
    if not value:
        raise ValidationError("トークンを入力してください")
    if len(value) > 1024:
        raise ValidationError("トークンが長すぎます (1024 文字まで)")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value) or any(ch.isspace() for ch in value):
        raise ValidationError("トークンに空白・制御文字は使えません")
    return value


def normalize_username(raw: str) -> str:
    value = (raw or "").strip()
    if not value:
        return DEFAULT_PAT_USERNAME
    if len(value) > 128 or not LABEL_RE.match(value):
        raise ValidationError("HTTPS ユーザー名は半角英数字と . _ - (128 文字まで) で入力してください")
    return value


def validate_label(raw: str) -> str:
    value = (raw or "").strip()
    if len(value) > 80:
        raise ValidationError("ラベルは 80 文字までです")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValidationError("ラベルに制御文字は使えません")
    return value


def parse_ssh_private_key(raw: str) -> tuple[str, str, str]:
    """Validate an unencrypted OpenSSH private key.

    Returns (normalized_private_key, authorized_key_line, ``SHA256:...`` fingerprint).
    """
    value = (raw or "").strip()
    if not value:
        raise ValidationError("SSH 秘密鍵を入力してください")
    if len(value) > 16384:
        raise ValidationError("SSH 秘密鍵が長すぎます")
    if "PRIVATE KEY" not in value:
        raise ValidationError(
            "パスフレーズなしの OpenSSH 形式秘密鍵を登録してください"
        )
    try:
        key = serialization.load_ssh_private_key(value.encode("utf-8"), password=None)
    except Exception:
        raise ValidationError(
            "パスフレーズなしの OpenSSH 形式秘密鍵を登録してください"
        ) from None
    try:
        public_key = key.public_key().public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        ).decode("ascii")
        raw_pub = key.public_key().public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        )
        # OpenSSH public key blob is base64 after the key type.
        parts = raw_pub.split()
        if len(parts) < 2:
            raise ValueError("unexpected public key")
        blob = base64.b64decode(parts[1])
        digest = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
        fingerprint = f"SHA256:{digest}"
    except Exception:
        raise ValidationError(
            "パスフレーズなしの OpenSSH 形式秘密鍵を登録してください"
        ) from None
    # Re-serialize without a passphrase so whatever was stored is canonical.
    try:
        normalized = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.OpenSSH,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii")
    except Exception:
        normalized = value
    return normalized, public_key, fingerprint


def ssh_fingerprint(public_key: str) -> str:
    parts = (public_key or "").split()
    if len(parts) < 2:
        return ""
    try:
        blob = base64.b64decode(parts[1])
    except Exception:
        return ""
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
    return f"SHA256:{digest}"


def validate_credential_inputs(
    host: str, kind: str, username: str, label: str, secret: str
) -> dict:
    """Validate common form fields. Returns normalized fields (without secret plaintext)."""
    normalized_host = normalize_host(host)
    if kind not in {"pat", "ssh"}:
        raise ValidationError("種類は PAT または SSH のどちらかです")
    label_value = validate_label(label)
    if kind == "pat":
        normalized_user = normalize_username(username)
        pat = validate_pat(secret)
        return {
            "host": normalized_host,
            "kind": kind,
            "username": normalized_user,
            "label": label_value,
            "secret": pat,
            "public_key": "",
        }
    normalized_user = (username or "").strip()
    if normalized_user:
        if len(normalized_user) > 128:
            raise ValidationError("ユーザー名が長すぎます")
    key_value, public_key, _fingerprint = parse_ssh_private_key(secret)
    return {
        "host": normalized_host,
        "kind": kind,
        "username": "",
        "label": label_value,
        "secret": key_value,
        "public_key": public_key,
    }


def build_sync_payload(rows: list[dict], decrypt) -> list[dict]:
    """Build the sync payload from DB rows; decryption failures are omitted."""
    payload: list[dict] = []
    for row in rows:
        try:
            secret = decrypt(row["secret_enc"])
        except Exception:
            continue
        payload.append(
            {
                "id": int(row["id"]),
                "host": row["host"],
                "kind": row["kind"],
                "username": row["username"] or "",
                "secret": secret,
                "public_key": row["public_key"] or "",
            }
        )
    return payload

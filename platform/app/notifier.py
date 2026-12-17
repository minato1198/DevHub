"""Signed webhook delivery for DevHub notifications (plan 14)."""

from __future__ import annotations

import hashlib
import hmac
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "DevHub-Notifier/1"


def build_payload(event: str, text: str) -> bytes:
    return json.dumps(
        {"text": text, "event": event}, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


def sign(secret: str, timestamp: int | str, body: bytes) -> str:
    message = f"{timestamp}.".encode("utf-8") + body
    digest = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def validate_webhook_url(raw: str) -> tuple[str | None, str]:
    """Return (normalized_url, error). Empty input is valid (disabled)."""
    value = (raw or "").strip()
    if not value:
        return "", ""
    if len(value) > 2048:
        return None, "URL が長すぎます (2048 文字まで)"
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in value):
        return None, "URL に空白・制御文字は使えません"
    try:
        parsed = urllib.parse.urlsplit(value)
    except ValueError:
        return None, "URL の形式が不正です"
    if parsed.scheme not in {"http", "https"}:
        return None, "URL は http:// または https:// で入力してください"
    if not parsed.hostname:
        return None, "URL にホスト名がありません"
    if parsed.fragment:
        return None, "URL に #fragment は使えません"
    return value, ""


def send_webhook(
    url: str,
    secret: str,
    event: str,
    text: str,
    delivery_key: str,
    timeout: float = 5,
    now: int | None = None,
) -> tuple[bool, str]:
    """POST one notification. Returns (ok, error_class) and never logs the URL."""
    normalized, error = validate_webhook_url(url)
    if normalized is None:
        return False, "invalid_url"
    if not normalized:
        return False, "invalid_url"
    body = build_payload(event, text)
    timestamp = int(time.time() if now is None else now)
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": USER_AGENT,
        "X-DevHub-Event": event,
        "X-DevHub-Delivery": delivery_key,
        "X-DevHub-Timestamp": str(timestamp),
    }
    if secret:
        headers["X-DevHub-Signature-256"] = sign(secret, timestamp, body)
    request = urllib.request.Request(normalized, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", response.getcode())
            if 200 <= status < 300:
                return True, ""
            return False, f"http_{status}"
    except urllib.error.HTTPError as exc:
        return False, f"http_{exc.code}"
    except (socket.timeout, TimeoutError):
        return False, "timeout"
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return False, "timeout"
        return False, "connection_error"
    except (OSError, ValueError):
        return False, "connection_error"

"""Load workspace template definitions from disk plus DB overrides (spec 08)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import db
from .config import settings as cfg

OPENCODE_PORT = 4096

TEMPLATE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")
IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9./:_-]{0,127}$")
SIDECAR_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def validate_spec(spec: dict) -> list[str]:
    """Return a list of human-readable problems; empty means the spec is safe."""
    errors: list[str] = []
    template_id = str(spec.get("id") or "")
    if not TEMPLATE_ID_RE.match(template_id):
        errors.append("id は半角小文字・数字・ハイフン 2〜31 文字 (先頭/末尾は英数)")
    ports = spec.get("ports")
    if not isinstance(ports, list) or not ports:
        errors.append("ports が空です (最低 1 個、OpenCode の offset 0 を含む)")
        ports = []
    offsets: list[int] = []
    for entry in ports:
        if not isinstance(entry, dict):
            errors.append("ports の各行はオブジェクトである必要があります")
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            errors.append("ports: 名前が空の行があります")
        try:
            container = int(entry.get("container"))
        except (TypeError, ValueError):
            errors.append(f"ports[{name or '?'}]: container が数値ではありません")
            continue
        if not 1 <= container <= 65535:
            errors.append(f"ports[{name}]: container は 1〜65535")
        try:
            offset = int(entry.get("offset"))
        except (TypeError, ValueError):
            errors.append(f"ports[{name}]: offset が数値ではありません")
            continue
        if offset == 0:
            offsets.append(0)
        elif 1 <= offset <= cfg.WORKSPACE_SLOT_STRIDE - 1:
            offsets.append(offset)
        else:
            errors.append(
                f"ports[{name}]: offset は 0 または 1〜{cfg.WORKSPACE_SLOT_STRIDE - 1} (ユーザーのポート帯を超える)"
            )
    if offsets.count(0) != 1:
        errors.append("offset 0 (OpenCode) がちょうど 1 個必要です")
    dup = sorted({o for o in offsets if o > 0 and offsets.count(o) > 1})
    if dup:
        errors.append(f"offset 重複: {', '.join(str(o) for o in dup)}")
    image = str(spec.get("image") or "")
    if image and not IMAGE_RE.match(image):
        errors.append("image は [a-z0-9./:_-] のみ使用可")
    sidecars = spec.get("sidecars", [])
    if not isinstance(sidecars, list):
        errors.append("sidecars は配列である必要があります")
    else:
        for sidecar in sidecars:
            if not isinstance(sidecar, dict) or not SIDECAR_NAME_RE.match(str(sidecar.get("name") or "")):
                errors.append("sidecars: name は半角小文字・数字・ハイフン 1〜63 文字")
    return errors


def _port_number(value, low: int, high: int) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if low <= number <= high else None


def _normalize(template_id: str, data: dict) -> dict:
    data["id"] = template_id
    data.setdefault("name", template_id)
    data.setdefault("description", "")
    data.setdefault("image", f"devhub/{template_id}:latest")
    data.setdefault("ports", [])
    data.setdefault("sidecars", [])
    data.setdefault("env", {})
    for key in ("ports", "sidecars"):
        if not isinstance(data[key], list):
            data[key] = []
    if not isinstance(data["env"], dict):
        data["env"] = {}

    ports: list[dict] = []
    for entry in data["ports"]:
        if not isinstance(entry, dict) or "container" not in entry:
            continue
        container = _port_number(entry["container"], 1, 65535)
        offset = _port_number(entry.get("offset", 0), 0, 255)
        if container is None or offset is None:
            continue
        ports.append(
            {
                **entry,
                "name": entry.get("name") or f"port-{container}",
                "container": container,
                "offset": offset,
            }
        )
    if not any(port["offset"] == 0 for port in ports):
        ports.insert(0, {"name": "OpenCode", "container": OPENCODE_PORT, "offset": 0})
    data["ports"] = ports
    data["sidecars"] = [s for s in data["sidecars"] if isinstance(s, dict) and s.get("name")]
    return data


def load_templates(directory: Path) -> dict[str, dict]:
    """Load `*/template.json`, then apply DB overrides (spec 08).

    A template with an unusable definition is skipped so a typo in one file
    cannot stop the portal from starting. The files are the seed; a DB row
    with the same id replaces the file version, and deleting the row
    restores it.
    """
    templates: dict[str, dict] = {}
    if directory.exists():
        for path in sorted(directory.glob("*/template.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            template_id = str(data.get("id") or path.parent.name)
            templates[template_id] = _normalize(template_id, data)
    try:
        overrides = db.list_template_specs()
    except Exception:  # DB unavailable at import time is not fatal
        overrides = {}
    for template_id, spec in overrides.items():
        spec.pop("_updated_at", None)
        templates[template_id] = _normalize(template_id, spec)
    return templates


def host_ports(template: dict, base_port: int) -> list[dict]:
    result = []
    for port in template.get("ports", []):
        item = dict(port)
        host = base_port + int(port["offset"])
        item["host"] = host
        if int(port["offset"]) > 0:
            item["container"] = host  # spec 13.3: preview ports share the number
        result.append(item)
    return result


def preview_span(template: dict) -> int:
    """How many preview ports a project of this template needs (offset 1..N)."""
    offsets = [int(port["offset"]) for port in template.get("ports", []) if int(port["offset"]) > 0]
    return max(offsets, default=1)

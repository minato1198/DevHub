"""Load workspace template definitions from disk."""

from __future__ import annotations

import json
from pathlib import Path

OPENCODE_PORT = 4096


def _port_number(value, low: int, high: int) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if low <= number <= high else None


def load_templates(directory: Path) -> dict[str, dict]:
    """Load `*/template.json`. A template with an unusable definition is skipped so a
    typo in one file cannot stop the portal from starting."""
    templates: dict[str, dict] = {}
    if not directory.exists():
        return templates
    for path in sorted(directory.glob("*/template.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        template_id = str(data.get("id") or path.parent.name)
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
        templates[template_id] = data
    return templates


def host_ports(template: dict, base_port: int) -> list[dict]:
    result = []
    for port in template.get("ports", []):
        item = dict(port)
        item["host"] = base_port + int(port["offset"])
        result.append(item)
    return result


def preview_span(template: dict) -> int:
    """How many preview ports a project of this template needs (offset 1..N)."""
    offsets = [int(port["offset"]) for port in template.get("ports", []) if int(port["offset"]) > 0]
    return max(offsets, default=1)

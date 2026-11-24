"""Load workspace template definitions from disk."""

from __future__ import annotations

import json
from pathlib import Path

OPENCODE_PORT = 4096


def load_templates(directory: Path) -> dict[str, dict]:
    templates: dict[str, dict] = {}
    if not directory.exists():
        return templates
    for path in sorted(directory.glob("*/template.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        template_id = str(data.get("id") or path.parent.name)
        data["id"] = template_id
        data.setdefault("name", template_id)
        data.setdefault("description", "")
        data.setdefault("image", f"devhub/{template_id}:latest")
        data.setdefault("ports", [])
        data.setdefault("sidecars", [])
        data.setdefault("env", {})

        ports = [p for p in data["ports"] if isinstance(p, dict) and "container" in p]
        if not any(int(p.get("offset", -1)) == 0 for p in ports):
            ports.insert(0, {"name": "OpenCode", "container": OPENCODE_PORT, "offset": 0})
        for port in ports:
            port.setdefault("name", f"port-{port['container']}")
            port["container"] = int(port["container"])
            port["offset"] = int(port.get("offset", 0))
        data["ports"] = ports
        templates[template_id] = data
    return templates


def host_ports(template: dict, base_port: int) -> list[dict]:
    result = []
    for port in template.get("ports", []):
        item = dict(port)
        item["host"] = base_port + int(port["offset"])
        result.append(item)
    return result

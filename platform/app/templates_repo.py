"""Load workspace template definitions from disk plus DB overrides (spec 08)."""

from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path

from . import db
from .config import settings as cfg

OPENCODE_PORT = 4096

TEMPLATE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")
IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9./:_-]{0,127}$")
SIDECAR_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
PORT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,31}$")
ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
ENV_RESERVED = {"PATH", "HOME", "USER", "SHELL", "PWD", "TMPDIR", "LANG"}
ENV_RESERVED_PREFIXES = ("LLM_", "DEVHUB_", "OPENCODE_")
SIDECAR_VOLUME_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
MEMORY_RE = re.compile(r"^(\d{1,6})(kb|mb|gb|k|m|g)?$", re.IGNORECASE)


def _as_int(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"[+-]?\d+", text):
            try:
                return int(text)
            except ValueError:
                return None
    return None


def _as_float(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        result = float(value)
    elif isinstance(value, str):
        try:
            result = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return result if math.isfinite(result) else None


def _memory_bytes(value: str) -> int | None:
    match = MEMORY_RE.fullmatch(value)
    if not match:
        return None
    amount = int(match.group(1))
    unit = (match.group(2) or "").lower()
    factor = {
        "": 1,
        "k": 1024,
        "kb": 1024,
        "m": 1024**2,
        "mb": 1024**2,
        "g": 1024**3,
        "gb": 1024**3,
    }[unit]
    return amount * factor


def _validate_env(
    env, *, allow_non_string: bool, max_total_bytes: int, reject_llm: bool
) -> list[str]:
    errors: list[str] = []
    if not isinstance(env, dict):
        return ["env は JSON object である必要があります"]
    if len(env) > 50:
        errors.append("env のキーは 50 個までです")
    total = 0
    for key, value in env.items():
        if not isinstance(key, str) or not ENV_KEY_RE.match(key):
            errors.append("env: キーは大文字英数字と _ (先頭は英字) で入力してください")
            continue
        if key in ENV_RESERVED or key.startswith(ENV_RESERVED_PREFIXES):
            errors.append(f"env[{key}]: 予約されている環境変数名です")
            continue
        if reject_llm and key.startswith("LLM_"):
            errors.append(f"env[{key}]: LLM_* は生成時に上書きされます")
            continue
        if allow_non_string:
            if not isinstance(value, (str, int, bool)):
                errors.append(f"env[{key}]: 値は文字列・整数・真偽値である必要があります")
                continue
            text = str(value)
        else:
            if not isinstance(value, str):
                errors.append(f"env[{key}]: 値は文字列である必要があります")
                continue
            text = value
        if "\0" in text:
            errors.append(f"env[{key}]: 値に NUL は使えません")
            continue
        if not allow_non_string and len(text) > 4096:
            errors.append(f"env[{key}]: 値は 4096 文字以内です")
            continue
        total += len(key.encode("utf-8")) + len(text.encode("utf-8"))
    if total > max_total_bytes:
        errors.append(f"env: 合計サイズが大きすぎます ({max_total_bytes // 1024} KiB まで)")
    return errors


def validate_spec(spec: dict) -> list[str]:
    """Return a list of human-readable problems; empty means the spec is safe.

    Messages never include env values or other secret-looking input.
    """
    errors: list[str] = []
    if not isinstance(spec, dict):
        return ["定義は JSON object である必要があります"]

    template_id = spec.get("id")
    if not isinstance(template_id, str) or not TEMPLATE_ID_RE.match(template_id):
        errors.append("id は半角小文字・数字・ハイフン 2〜31 文字 (先頭/末尾は英数)")
        template_id = str(template_id or "")

    name = spec.get("name")
    if not isinstance(name, str) or not (1 <= len(name.strip()) <= 60):
        errors.append("name は 1〜60 文字の文字列である必要があります")

    description = spec.get("description", "")
    if description is None:
        description = ""
    if not isinstance(description, str):
        errors.append("description は文字列である必要があります")
    elif len(description) > 200:
        errors.append("description は 200 文字以内です")

    # ports
    ports = spec.get("ports")
    if not isinstance(ports, list) or not ports:
        errors.append("ports が空です (最低 1 個、OpenCode の offset 0 を含む)")
        ports = []
    names_seen: set[str] = set()
    offsets: list[int] = []
    stride = cfg.WORKSPACE_SLOT_STRIDE
    for entry in ports:
        if not isinstance(entry, dict):
            errors.append("ports の各行はオブジェクトである必要があります")
            continue
        port_name = entry.get("name")
        if not isinstance(port_name, str) or not PORT_NAME_RE.match(port_name.strip()):
            errors.append("ports: 名前は英数字・スペース・. _ - の 1〜32 文字で入力してください")
            port_name = ""
        else:
            port_name = port_name.strip()
            if port_name.lower() in names_seen:
                errors.append(f"ports[{port_name}]: 名前が重複しています")
            names_seen.add(port_name.lower())
        container = _as_int(entry.get("container"))
        if container is None:
            errors.append(f"ports[{port_name or '?'}]: container が整数ではありません")
            continue
        if not 1 <= container <= 65535:
            errors.append(f"ports[{port_name}]: container は 1〜65535")
        offset = _as_int(entry.get("offset"))
        if offset is None:
            errors.append(f"ports[{port_name or '?'}]: offset が整数ではありません")
            continue
        if not 0 <= offset <= stride - 1:
            errors.append(
                f"ports[{port_name}]: offset は 0 または 1〜{stride - 1} (ユーザーのポート帯を超える)"
            )
            continue
        if offset == 0 and container != OPENCODE_PORT:
            errors.append(f"ports[{port_name}]: offset 0 (OpenCode) の container は {OPENCODE_PORT} です")
        offsets.append(offset)
    if offsets.count(0) != 1:
        errors.append("offset 0 (OpenCode) がちょうど 1 個必要です")
    dup = sorted({o for o in offsets if o > 0 and offsets.count(o) > 1})
    if dup:
        errors.append(f"offset 重複: {', '.join(str(o) for o in dup)}")

    # image
    image = spec.get("image")
    if image is None or image == "":
        image = f"devhub/{template_id}:latest"
    if not isinstance(image, str):
        errors.append("image は文字列である必要があります")
    elif ".." in image or not IMAGE_RE.match(image):
        errors.append("image は [a-z0-9./:_-] のみ使用可 (.. は不可)")

    # env (optional)
    if "env" in spec:
        errors.extend(_validate_env(spec.get("env"), allow_non_string=False, max_total_bytes=32 * 1024, reject_llm=False))

    # sidecars
    sidecars = spec.get("sidecars", [])
    if not isinstance(sidecars, list):
        errors.append("sidecars は配列である必要があります")
    else:
        sidecar_names: set[str] = set()
        for sidecar in sidecars:
            if not isinstance(sidecar, dict) or not isinstance(sidecar.get("name"), str) or not SIDECAR_NAME_RE.match(sidecar.get("name")):
                errors.append("sidecars: name は半角小文字・数字・ハイフン 1〜63 文字")
                continue
            sc_name = sidecar["name"]
            if sc_name in sidecar_names:
                errors.append(f"sidecars[{sc_name}]: name が重複しています")
            sidecar_names.add(sc_name)
            sc_image = sidecar.get("image")
            if not isinstance(sc_image, str) or not sc_image or ".." in sc_image or not IMAGE_RE.match(sc_image):
                errors.append(f"sidecars[{sc_name}]: image が不正です")
            if "env" in sidecar:
                for message in _validate_env(
                    sidecar.get("env"),
                    allow_non_string=True,
                    max_total_bytes=16 * 1024,
                    reject_llm=True,
                ):
                    errors.append(f"sidecars[{sc_name}]: {message}")
            volumes = sidecar.get("volumes", [])
            if not isinstance(volumes, list):
                errors.append(f"sidecars[{sc_name}]: volumes は配列である必要があります")
            else:
                vol_names: set[str] = set()
                targets: set[str] = set()
                for mount in volumes:
                    if not isinstance(mount, dict):
                        errors.append(f"sidecars[{sc_name}]: volumes の各要素はオブジェクトである必要があります")
                        continue
                    vol_name = mount.get("name", "data")
                    if not isinstance(vol_name, str) or not SIDECAR_VOLUME_NAME_RE.match(vol_name):
                        errors.append(f"sidecars[{sc_name}]: volumes.name は半角小文字・数字・ハイフン 1〜31 文字")
                    elif vol_name in vol_names:
                        errors.append(f"sidecars[{sc_name}]: volumes.name {vol_name} が重複しています")
                    else:
                        vol_names.add(vol_name)
                    target = mount.get("target")
                    if (
                        not isinstance(target, str)
                        or not target.startswith("/")
                        or target == "/"
                        or ".." in target.split("/")
                        or "\0" in target
                        or len(target) > 256
                    ):
                        errors.append(f"sidecars[{sc_name}]: volumes.target は / で始まる安全な絶対パス")
                    elif target in targets:
                        errors.append(f"sidecars[{sc_name}]: volumes.target {target} が重複しています")
                    else:
                        targets.add(target)
            memory = sidecar.get("memory", "512m")
            if not isinstance(memory, str) or not MEMORY_RE.fullmatch(memory):
                errors.append(f"sidecars[{sc_name}]: memory は数値+単位 (例 512m / 2g)")
            else:
                mem_bytes = _memory_bytes(memory)
                if mem_bytes is None or not (6 * 1024**2 <= mem_bytes <= 1024**4):
                    errors.append(f"sidecars[{sc_name}]: memory は 6MiB〜1TiB")
            cpus = _as_float(sidecar.get("cpus", 0.5))
            if cpus is None or not 0.1 <= cpus <= 64:
                errors.append(f"sidecars[{sc_name}]: cpus は 0.1〜64")
            pids = _as_int(sidecar.get("pids", 256))
            if pids is None or not 32 <= pids <= 1_000_000:
                errors.append(f"sidecars[{sc_name}]: pids は 32〜1000000")
            if "command" in sidecar and sidecar.get("command") is not None:
                command = sidecar.get("command")
                if isinstance(command, str):
                    if not command.strip():
                        errors.append(f"sidecars[{sc_name}]: command が空です")
                elif isinstance(command, list):
                    if not 1 <= len(command) <= 128 or any(
                        not isinstance(part, str) or not part.strip() for part in command
                    ):
                        errors.append(f"sidecars[{sc_name}]: command は空でない文字列の配列 (1〜128)")
                else:
                    errors.append(f"sidecars[{sc_name}]: command は文字列または文字列の配列")
    return errors


def _normalize(template_id: str, data: dict) -> dict:
    """Add defaults on a deep copy without dropping or coercing bad values."""
    result = copy.deepcopy(data) if isinstance(data, dict) else {}
    result["id"] = template_id
    result.setdefault("name", template_id)
    result.setdefault("description", "")
    result.setdefault("image", f"devhub/{template_id}:latest")
    result.setdefault("ports", [])
    result.setdefault("sidecars", [])
    result.setdefault("env", {})
    return result


def _coerce(spec: dict) -> dict:
    """Convert validated numeric port fields to ints for runtime use."""
    result = copy.deepcopy(spec)
    for port in result.get("ports", []):
        if isinstance(port, dict):
            if "container" in port:
                port["container"] = _as_int(port["container"])
            if "offset" in port:
                port["offset"] = _as_int(port["offset"])
    return result


def load_templates_report(directory: Path) -> tuple[dict[str, dict], list[dict]]:
    templates: dict[str, dict] = {}
    errors: list[dict] = []
    seen_file_ids: set[str] = set()
    if directory.exists():
        for path in sorted(directory.glob("*/template.json")):
            fallback_id = path.parent.name
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                errors.append(
                    {"id": fallback_id, "source": "file", "errors": ["template.json を JSON として読めません"]}
                )
                continue
            if not isinstance(data, dict):
                errors.append(
                    {"id": fallback_id, "source": "file", "errors": ["template.json は JSON object である必要があります"]}
                )
                continue
            raw_id = data.get("id")
            if raw_id is None or raw_id == "":
                template_id = fallback_id
            elif isinstance(raw_id, str):
                template_id = raw_id
            else:
                errors.append(
                    {"id": fallback_id, "source": "file", "errors": ["id は文字列である必要があります"]}
                )
                continue
            normalized = _normalize(template_id, data)
            problems = validate_spec(normalized)
            if problems:
                errors.append({"id": template_id, "source": "file", "errors": problems})
                continue
            if template_id in seen_file_ids:
                errors.append(
                    {"id": template_id, "source": "file", "errors": ["同じ id の定義が複数あります (先勝ち)"]}
                )
                continue
            seen_file_ids.add(template_id)
            templates[template_id] = _coerce(normalized)
    try:
        override_rows = db.list_template_spec_rows()
    except Exception:  # DB unavailable at import time is not fatal
        override_rows = []
    for row in override_rows:
        template_id = row["id"]
        try:
            parsed = json.loads(row["spec"])
        except json.JSONDecodeError:
            errors.append(
                {
                    "id": template_id,
                    "source": "db",
                    "errors": ["DB の template spec を JSON として読めません"],
                }
            )
            continue
        if not isinstance(parsed, dict):
            errors.append(
                {
                    "id": template_id,
                    "source": "db",
                    "errors": ["DB の template spec は JSON object である必要があります"],
                }
            )
            continue
        spec = dict(parsed)
        spec.pop("_updated_at", None)
        spec_id = spec.get("id")
        if spec_id is None or spec_id == "":
            spec["id"] = template_id
        elif spec_id != template_id:
            errors.append(
                {
                    "id": template_id,
                    "source": "db",
                    "errors": ["id が DB のキーと一致しません"],
                }
            )
            continue
        normalized = _normalize(template_id, spec)
        problems = validate_spec(normalized)
        if problems:
            errors.append({"id": template_id, "source": "db", "errors": problems})
            continue
        templates[template_id] = _coerce(normalized)
    return templates, errors


def load_templates(directory: Path, errors: list[dict] | None = None) -> dict[str, dict]:
    """Load `*/template.json`, then apply DB overrides (spec 08 / plan 12).

    Invalid definitions are skipped and reported; the portal keeps running.
    """
    templates, problems = load_templates_report(directory)
    if errors is not None:
        errors.extend(problems)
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

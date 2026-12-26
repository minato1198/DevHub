"""Multi-model OpenAI-compatible LLM settings shared by the portal."""

from __future__ import annotations

import json

MAX_MODELS = 64
MAX_MODEL_ID = 256
MAX_MODEL_NAME = 200
CONTEXT_MIN, CONTEXT_MAX = 1024, 1048576
OUTPUT_MIN, OUTPUT_MAX = 256, 262144
DEFAULT_CONTEXT = 32768
DEFAULT_OUTPUT = 8192
DISCOVERY_FORMATS = ("off", "openai", "litellm")


def _as_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"true", "1", "yes", "on"}:
        return True
    if text in {"false", "0", "no", "off"}:
        return False
    return default


def _as_int(value, default: int, low: int, high: int) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return number if low <= number <= high else default


def valid_model_id(model_id: str) -> bool:
    if not 1 <= len(model_id) <= MAX_MODEL_ID:
        return False
    if model_id != model_id.strip():
        return False
    # '#' starts an OpenCode variant selector; control characters break logs/UI.
    return not any(ord(ch) < 32 or ord(ch) == 127 or ch == "#" for ch in model_id)


def legacy_model(settings: dict) -> dict:
    """Single-model settings written before multi-model support (and .env)."""
    model_id = str(settings.get("llm_model_id") or "coder").strip() or "coder"
    return {
        "id": model_id,
        "name": str(settings.get("llm_model_name") or "").strip(),
        "context": _as_int(settings.get("llm_context"), DEFAULT_CONTEXT, CONTEXT_MIN, CONTEXT_MAX),
        "output": _as_int(settings.get("llm_output"), DEFAULT_OUTPUT, OUTPUT_MIN, OUTPUT_MAX),
        "tools": _as_bool(settings.get("llm_tools"), True),
        "reasoning": _as_bool(settings.get("llm_reasoning"), False),
        "vision": _as_bool(settings.get("llm_vision"), False),
    }


def normalize_model(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    model_id = str(raw.get("id") or "").strip()
    if not valid_model_id(model_id):
        return None
    name = str(raw.get("name") or "").strip()[:MAX_MODEL_NAME]
    return {
        "id": model_id,
        "name": name,
        "context": _as_int(raw.get("context"), DEFAULT_CONTEXT, CONTEXT_MIN, CONTEXT_MAX),
        "output": _as_int(raw.get("output"), DEFAULT_OUTPUT, OUTPUT_MIN, OUTPUT_MAX),
        "tools": _as_bool(raw.get("tools"), True),
        "reasoning": _as_bool(raw.get("reasoning"), False),
        "vision": _as_bool(raw.get("vision"), False),
    }


def parse_models(raw) -> list[dict]:
    """Parse a stored JSON string (or list) into unique valid model entries."""
    if isinstance(raw, str):
        if not raw.strip():
            return []
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return []
    if not isinstance(raw, list):
        return []
    models: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        model = normalize_model(item)
        if model is None or model["id"] in seen:
            continue
        seen.add(model["id"])
        models.append(model)
        if len(models) >= MAX_MODELS:
            break
    return models


def resolve_models(settings: dict) -> tuple[list[dict], str]:
    """Return (models, default model id), falling back to legacy fields."""
    models = parse_models(settings.get("llm_models"))
    if not models:
        models = [legacy_model(settings)]
    ids = {model["id"] for model in models}
    default = str(settings.get("llm_model_id") or "").strip()
    if default not in ids:
        default = models[0]["id"]
    return models, default


def resolve_discovery(settings: dict) -> str:
    value = str(settings.get("llm_model_discovery") or "openai").strip().lower()
    return value if value in DISCOVERY_FORMATS else "openai"


def models_env_json(models: list[dict]) -> str:
    return json.dumps(models, ensure_ascii=False, separators=(",", ":"))


def parse_model_rows(
    ids: list[str],
    names: list[str],
    contexts: list[str],
    outputs: list[str],
    tools: list[str],
    reasonings: list[str],
    visions: list[str],
) -> tuple[list[dict], str | None]:
    """Validate the admin form's repeated model rows.

    Returns (models, error). Completely blank rows (id and name empty) are
    ignored so the form can leave an empty "add" row.
    """
    count = max(len(ids), len(names), len(contexts), len(outputs), len(tools), len(reasonings), len(visions))

    def at(values: list[str], index: int) -> str:
        return values[index].strip() if index < len(values) else ""

    models: list[dict] = []
    seen: set[str] = set()
    for index in range(count):
        model_id = at(ids, index)
        name = at(names, index)
        raw_context = at(contexts, index)
        raw_output = at(outputs, index)
        raw_tools = at(tools, index)
        raw_reasoning = at(reasonings, index)
        raw_vision = at(visions, index)
        if not model_id and not name:
            continue
        row = index + 1
        if not model_id:
            return [], f"{row} 行目: モデルIDを入力してください。"
        if not valid_model_id(model_id):
            return [], (
                f"{row} 行目: モデルIDは1〜{MAX_MODEL_ID}文字で、"
                "制御文字と # は使えません。"
            )
        if model_id in seen:
            return [], f"{row} 行目: モデルID {model_id} が重複しています。"
        if len(name) > MAX_MODEL_NAME:
            return [], f"{row} 行目: 表示名は{MAX_MODEL_NAME}文字以内にしてください。"
        try:
            context = int(raw_context or str(DEFAULT_CONTEXT))
        except ValueError:
            return [], f"{row} 行目: コンテキスト長は整数で入力してください。"
        if not CONTEXT_MIN <= context <= CONTEXT_MAX:
            return [], f"{row} 行目: コンテキスト長は {CONTEXT_MIN}〜{CONTEXT_MAX} の範囲で入力してください。"
        try:
            output = int(raw_output or str(DEFAULT_OUTPUT))
        except ValueError:
            return [], f"{row} 行目: 最大出力は整数で入力してください。"
        if not OUTPUT_MIN <= output <= OUTPUT_MAX:
            return [], f"{row} 行目: 最大出力は {OUTPUT_MIN}〜{OUTPUT_MAX} の範囲で入力してください。"
        seen.add(model_id)
        models.append(
            {
                "id": model_id,
                "name": name,
                "context": context,
                "output": output,
                "tools": _as_bool(raw_tools, True),
                "reasoning": _as_bool(raw_reasoning, False),
                "vision": _as_bool(raw_vision, False),
            }
        )
        if len(models) > MAX_MODELS:
            return [], f"モデルは最大 {MAX_MODELS} 件までです。"
    if not models:
        return [], "モデルを1つ以上設定してください。"
    return models, None

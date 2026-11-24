#!/usr/bin/env python3
"""Generate the per-workspace OpenCode config from environment variables."""

import json
import os
from pathlib import Path


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def main() -> None:
    home = Path(os.environ.get("HOME", "/home/dev"))
    config_dir = home / ".config" / "opencode"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "opencode.json"

    base_url = env("LLM_BASE_URL").rstrip("/")
    model_id = env("LLM_MODEL_ID", "coder") or "coder"
    model_name = env("LLM_MODEL_NAME", model_id) or model_id
    api_key = env("LLM_API_KEY")
    tools = env("LLM_TOOLS", "true").lower() == "true"
    vision = env("LLM_VISION", "false").lower() == "true"
    reasoning = env("LLM_REASONING", "false").lower() == "true"

    config: dict = {"$schema": "https://opencode.ai/config.json"}

    if base_url:
        settings: dict = {"baseURL": base_url}
        capabilities: dict = {
            "tools": tools,
            "input": ["text", "image"] if vision else ["text"],
            "output": ["text"],
        }
        if reasoning:
            capabilities["reasoning"] = {"supported": True}
        provider: dict = {
            "name": env("LLM_PROVIDER_NAME", "Local LLM"),
            "package": "@opencode/ai/providers/openai-compatible",
            "settings": settings,
            "models": {
                model_id: {
                    "name": model_name,
                    "modelID": model_id,
                    "capabilities": capabilities,
                    "limit": {
                        "context": int(env("LLM_CONTEXT", "32768")),
                        "output": int(env("LLM_OUTPUT", "8192")),
                    },
                }
            },
        }
        if api_key:
            provider["env"] = ["LLM_API_KEY"]
            settings["apiKey"] = "{env:LLM_API_KEY}"
        config["providers"] = {"local": provider}
        config["model"] = f"local/{model_id}"
        if env("LLM_LOCAL_ONLY", "true").lower() == "true":
            # Hide the built-in providers so users cannot reach external models.
            config["enabled_providers"] = ["local"]

    config_path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n")
    print(f"wrote {config_path}")


if __name__ == "__main__":
    main()

"""Multi-model LLM settings, workspace env and configure.py generation."""

from __future__ import annotations

import importlib.util
import json
import sys
import urllib.parse
from pathlib import Path

from app import db, llm_config
from app.docker_manager import DockerManager

from conftest import current_csrf, login_ok


def _model_row(
    model_id: str,
    name: str = "",
    context: int = 32768,
    output: int = 8192,
    tools: str = "true",
    reasoning: str = "false",
    reasoning_efforts: str = "",
    vision: str = "false",
) -> dict[str, str]:
    return {
        "llm_model_row_id": model_id,
        "llm_model_row_name": name,
        "llm_model_row_context": str(context),
        "llm_model_row_output": str(output),
        "llm_model_row_tools": tools,
        "llm_model_row_reasoning": reasoning,
        "llm_model_row_reasoning_efforts": reasoning_efforts,
        "llm_model_row_vision": vision,
    }


def _post_settings(client, csrf: str, rows: list[dict[str, str]], **extra):
    data: list[tuple[str, str]] = [("csrf", csrf), ("llm_models_present", "1")]
    data.extend((key, str(value)) for key, value in extra.items())
    for row in rows:
        data.extend(row.items())
    return client.post(
        "/admin/settings",
        content=urllib.parse.urlencode(data),
        headers={"content-type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )


def test_admin_saves_multiple_models_default_discovery_and_env(cfg, client):
    login_ok(client)
    page = client.get("/admin/settings")
    assert page.status_code == 200
    assert "llm_model_discovery" in page.text

    token = current_csrf(client, "/admin/settings")
    response = _post_settings(
        client,
        token,
        [
            _model_row(
                "qwen-coder",
                "Qwen Coder",
                context=131072,
                output=32000,
                reasoning="true",
                reasoning_efforts="low, high, max",
            ),
            _model_row(
                "gpt-mini",
                "",
                context=65536,
                output=4096,
                tools="false",
                vision="true",
            ),
        ],
        llm_base_url="http://192.0.2.10:4000/v1",
        llm_api_key="sk-litellm-test",
        llm_provider_name="LiteLLM",
        llm_model_discovery="litellm",
        llm_default_model="qwen-coder",
        llm_local_only="true",
    )
    assert response.status_code == 303

    settings = db.get_settings()
    models, default_id = llm_config.resolve_models(settings)
    assert default_id == "qwen-coder"
    assert [model["id"] for model in models] == ["qwen-coder", "gpt-mini"]
    assert models[0]["reasoning_efforts"] == ["low", "high", "max"]
    assert models[1]["reasoning_efforts"] == []
    assert default_id in {model["id"] for model in models}
    assert settings["llm_model_id"] == "qwen-coder"
    assert settings["llm_model_name"] == "Qwen Coder"
    assert settings["llm_context"] == "131072"
    assert settings["llm_output"] == "32000"
    assert settings["llm_tools"] == "true"
    assert settings["llm_reasoning"] == "true"
    assert settings["llm_reasoning_efforts"] == "low,high,max"
    assert settings["llm_vision"] == "false"
    assert settings["llm_model_discovery"] == "litellm"
    assert settings["llm_base_url"] == "http://192.0.2.10:4000/v1"

    # GET renders both rows and marks the chosen default.
    edit = client.get("/admin/settings")
    assert "qwen-coder" in edit.text
    assert "gpt-mini" in edit.text
    assert 'value="low, high, max"' in edit.text
    assert '<option value="qwen-coder" selected>' in edit.text

    # Dashboard summary reflects multi-model settings.
    dashboard = client.get("/")
    assert dashboard.status_code == 200
    assert "2 件" in dashboard.text
    assert "LiteLLM /v1/model/info" in dashboard.text

    admin = db.get_user_by_name("admin")
    ws = {
        "user_id": admin["id"],
        "container_name": "devhub-ws-admin",
        "template_id": "react-vite-fastapi",
        "base_port": 30000,
        "opencode_password": "pw",
    }
    template = {
        "env": {"TEMPLATE_ONLY": "1"},
        "ports": [{"name": "OpenCode", "container": 4096, "offset": 0}],
    }
    env = DockerManager(cfg, {})._workspace_env(ws, template, settings)
    env_models = json.loads(env["LLM_MODELS"])
    assert [model["id"] for model in env_models] == ["qwen-coder", "gpt-mini"]
    assert env_models[1] == {
        "id": "gpt-mini",
        "name": "",
        "context": 65536,
        "output": 4096,
        "tools": False,
        "reasoning": False,
        "reasoning_efforts": [],
        "vision": True,
    }
    assert env["LLM_MODEL_ID"] == "qwen-coder"
    assert env["LLM_MODEL_NAME"] == "Qwen Coder"
    assert env["LLM_MODEL_DISCOVERY"] == "litellm"
    assert env["LLM_CONTEXT"] == "131072"
    assert env["LLM_OUTPUT"] == "32000"
    assert env["LLM_TOOLS"] == "true"
    assert env["LLM_REASONING"] == "true"
    assert env["LLM_REASONING_EFFORTS"] == "low,high,max"
    assert env["LLM_VISION"] == "false"
    assert env["LLM_API_KEY"] == "sk-litellm-test"
    assert env["TEMPLATE_ONLY"] == "1"


def test_admin_defaults_reasoning_efforts_when_blank(cfg, client):
    login_ok(client)
    token = current_csrf(client, "/admin/settings")
    response = _post_settings(
        client,
        token,
        [_model_row("reasoner", "Reasoner", reasoning="true")],
        llm_base_url="http://192.0.2.10:4000/v1",
        llm_model_discovery="off",
    )
    assert response.status_code == 303
    settings = db.get_settings()
    models, _ = llm_config.resolve_models(settings)
    assert models[0]["reasoning_efforts"] == ["low", "medium", "high"]
    assert settings["llm_reasoning_efforts"] == "low,medium,high"
    page = client.get("/admin/settings")
    assert 'value="low, medium, high"' in page.text


def test_admin_rejects_invalid_model_rows_and_partial_post_preserves(cfg, client):
    login_ok(client)
    token = current_csrf(client, "/admin/settings")
    saved = _post_settings(
        client,
        token,
        [_model_row("model-a", "Model A")],
        llm_base_url="http://192.0.2.10:4000/v1",
        llm_model_discovery="openai",
    )
    assert saved.status_code == 303
    before = db.get_settings()

    cases = [
        (
            [_model_row("dup"), _model_row("dup")],
            "重複",
        ),
        (
            [_model_row("bad#id")],
            "使えません",
        ),
        (
            [_model_row("too-small", context=10)],
            "範囲",
        ),
        (
            [_model_row("too-large", output=9999999)],
            "範囲",
        ),
        (
            [_model_row("bad-effort", reasoning="true", reasoning_efforts="low, high;rm")],
            "推論レベル",
        ),
        (
            [
                _model_row(
                    "too-many-efforts",
                    reasoning="true",
                    reasoning_efforts=",".join(f"level{i}" for i in range(9)),
                )
            ],
            "最大 8 件",
        ),
        (
            [_model_row("", "")],
            "1つ以上",
        ),
    ]
    for rows, expected in cases:
        response = _post_settings(client, token, rows)
        assert response.status_code == 200, rows
        assert expected in response.text
        assert db.get_settings()["llm_models"] == before["llm_models"]

    # Partial POSTs (webhook/monitoring saves) keep the model table.
    partial = client.post(
        "/admin/settings",
        data={"csrf": token, "disk_warn_percent": "75"},
        follow_redirects=False,
    )
    assert partial.status_code == 303
    after = db.get_settings()
    assert after["llm_models"] == before["llm_models"]
    assert after["llm_model_id"] == "model-a"
    assert after["llm_base_url"] == "http://192.0.2.10:4000/v1"
    assert after["llm_model_discovery"] == "openai"


def _load_configure():
    root = Path(__file__).resolve().parents[1]
    path = root / "base" / "configure.py"
    spec = importlib.util.spec_from_file_location("devhub_configure_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_configure_generates_multiple_models_and_discovery(tmp_path, monkeypatch):
    module = _load_configure()
    monkeypatch.setattr(module, "ensure_git", lambda project_dir: None)
    monkeypatch.setattr(module, "write_agents_md", lambda workspace: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "http://192.0.2.10:4000/v1/")
    monkeypatch.setenv("LLM_MODEL_ID", "vendor/model-b")
    monkeypatch.setenv("LLM_MODEL_DISCOVERY", "litellm")
    monkeypatch.setenv("LLM_API_KEY", "sk-secret-value")
    monkeypatch.setenv("LLM_LOCAL_ONLY", "true")
    monkeypatch.setenv(
        "LLM_MODELS",
        json.dumps(
            [
                {
                    "id": "model-a",
                    "name": "Model A",
                    "context": 65536,
                    "output": 4096,
                    "tools": True,
                    "reasoning": False,
                    "vision": True,
                },
                {
                    "id": "vendor/model-b",
                    "name": "Model B",
                    "context": 131072,
                    "output": 32000,
                    "tools": False,
                    "reasoning": True,
                    "reasoning_efforts": ["minimal", "high"],
                    "vision": False,
                },
            ]
        ),
    )

    module.main()
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    raw = config_path.read_text(encoding="utf-8")
    assert "sk-secret-value" not in raw
    config = json.loads(raw)
    assert config["model"] == "local/vendor/model-b"
    assert config["enabled_providers"] == ["local"]
    provider = config["providers"]["local"]
    assert provider["name"] == "Local LLM"
    assert provider["package"] == "@opencode/ai/providers/openai-compatible"
    assert provider["settings"]["baseURL"] == "http://192.0.2.10:4000/v1"
    assert provider["settings"]["apiKey"] == "{env:LLM_API_KEY}"
    assert provider["env"] == ["LLM_API_KEY"]
    assert provider["discovery"] == {"format": "litellm"}
    assert set(provider["models"]) == {"model-a", "vendor/model-b"}
    assert provider["models"]["model-a"]["capabilities"] == {
        "tools": True,
        "input": ["text", "image"],
        "output": ["text"],
        "reasoning": {"supported": False},
    }
    assert provider["models"]["model-a"]["limit"] == {"context": 65536, "output": 4096}
    assert provider["models"]["vendor/model-b"]["capabilities"] == {
        "tools": False,
        "input": ["text"],
        "output": ["text"],
        "reasoning": {"supported": True, "effort": ["minimal", "high"]},
    }
    assert provider["models"]["vendor/model-b"]["limit"] == {
        "context": 131072,
        "output": 32000,
    }


def test_configure_falls_back_to_single_legacy_model(tmp_path, monkeypatch):
    module = _load_configure()
    monkeypatch.setattr(module, "ensure_git", lambda project_dir: None)
    monkeypatch.setattr(module, "write_agents_md", lambda workspace: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "http://192.0.2.20:8000/v1")
    monkeypatch.setenv("LLM_MODEL_ID", "legacy-coder")
    monkeypatch.setenv("LLM_MODEL_NAME", "Legacy Coder")
    monkeypatch.setenv("LLM_CONTEXT", "16384")
    monkeypatch.setenv("LLM_OUTPUT", "2048")
    monkeypatch.setenv("LLM_TOOLS", "false")
    monkeypatch.setenv("LLM_REASONING", "true")
    monkeypatch.setenv("LLM_VISION", "true")
    monkeypatch.setenv("LLM_MODEL_DISCOVERY", "off")
    monkeypatch.setenv("LLM_LOCAL_ONLY", "false")
    monkeypatch.delenv("LLM_MODELS", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)

    module.main()
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    raw = config_path.read_text(encoding="utf-8")
    assert "sk-secret-value" not in raw
    config = json.loads(raw)
    assert config["model"] == "local/legacy-coder"
    assert "enabled_providers" not in config
    provider = config["providers"]["local"]
    assert "discovery" not in provider
    assert "env" not in provider
    assert "apiKey" not in provider["settings"]
    model = provider["models"]["legacy-coder"]
    assert model["name"] == "Legacy Coder"
    assert model["capabilities"] == {
        "tools": False,
        "input": ["text", "image"],
        "output": ["text"],
        "reasoning": {
            "supported": True,
            "effort": ["low", "medium", "high"],
        },
    }
    assert model["limit"] == {"context": 16384, "output": 2048}


def test_configure_uses_legacy_reasoning_efforts_env(tmp_path, monkeypatch):
    module = _load_configure()
    monkeypatch.setattr(module, "ensure_git", lambda project_dir: None)
    monkeypatch.setattr(module, "write_agents_md", lambda workspace: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "http://192.0.2.20:8000/v1")
    monkeypatch.setenv("LLM_MODEL_ID", "reasoner")
    monkeypatch.setenv("LLM_REASONING", "true")
    monkeypatch.setenv("LLM_REASONING_EFFORTS", "low, HIGH, low, bad value")
    monkeypatch.setenv("LLM_MODEL_DISCOVERY", "off")
    monkeypatch.delenv("LLM_MODELS", raising=False)

    module.main()
    config = json.loads(
        (tmp_path / ".config" / "opencode" / "opencode.json").read_text(encoding="utf-8")
    )
    reasoning = config["providers"]["local"]["models"]["reasoner"]["capabilities"]["reasoning"]
    assert reasoning == {"supported": True, "effort": ["low", "high"]}

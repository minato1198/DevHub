"""Template validation, loading, env handling and admin template routes (plan 12/16)."""

from __future__ import annotations

import copy
import json

import pytest

from app import db, templates_repo

from conftest import current_csrf, login_ok, write_template


def _errors(spec):
    return templates_repo.validate_spec(spec)


def test_valid_spec_has_no_errors(valid_spec):
    assert _errors(valid_spec) == []


def test_ports_validation(valid_spec):
    spec = copy.deepcopy(valid_spec)
    spec["ports"] = []
    assert _errors(spec)

    spec = copy.deepcopy(valid_spec)
    spec["ports"] = [{"name": "Web", "container": 5173, "offset": 1}]
    assert any("offset 0" in e for e in _errors(spec))

    spec = copy.deepcopy(valid_spec)
    spec["ports"].append({"name": "Also OpenCode", "container": 4096, "offset": 0})
    assert any("offset 0" in e for e in _errors(spec))

    spec = copy.deepcopy(valid_spec)
    spec["ports"].append({"name": "API", "container": 8000, "offset": 1})
    assert any("重複" in e for e in _errors(spec))

    spec = copy.deepcopy(valid_spec)
    spec["ports"][1]["container"] = 70000
    assert _errors(spec)

    spec = copy.deepcopy(valid_spec)
    spec["ports"][0]["container"] = 5173
    assert any("4096" in e for e in _errors(spec))

    spec = copy.deepcopy(valid_spec)
    from app.config import settings as cfg

    spec["ports"][1]["offset"] = cfg.WORKSPACE_SLOT_STRIDE
    assert _errors(spec)

    spec = copy.deepcopy(valid_spec)
    spec["ports"].append({"name": "web", "container": 8000, "offset": 2})
    assert any("重複" in e for e in _errors(spec))

    spec = copy.deepcopy(valid_spec)
    spec["ports"][0]["container"] = True
    assert _errors(spec)

    spec = copy.deepcopy(valid_spec)
    spec["ports"][1]["offset"] = True
    assert _errors(spec)

    # Numeric strings from the admin form are accepted and coerced on load.
    spec = copy.deepcopy(valid_spec)
    spec["ports"][0]["container"] = "4096"
    spec["ports"][0]["offset"] = "0"
    assert _errors(spec) == []
    coerced = templates_repo._coerce(spec)
    assert coerced["ports"][0]["container"] == 4096
    assert coerced["ports"][0]["offset"] == 0


def test_env_validation(valid_spec):
    for env, expected in [
        ([], "JSON object"),
        ({"lower": "x"}, "キー"),
        ({"PATH": "/x"}, "予約"),
        ({"LLM_API_KEY": "x"}, "予約"),
        ({"DEVHUB_SECRET": "x"}, "予約"),
        ({"OPENCODE_PASSWORD": "x"}, "予約"),
        ({"OK_KEY": 123}, "文字列"),
        ({"OK_KEY": "a\0b"}, "NUL"),
        ({"OK_KEY": "x" * 4097}, "4096"),
    ]:
        spec = copy.deepcopy(valid_spec)
        spec["env"] = env
        errors = _errors(spec)
        assert errors, env
        assert any(expected in e for e in errors), (env, errors)
    # Error messages must never echo env values.
    spec = copy.deepcopy(valid_spec)
    spec["env"] = {"OK": "super-secret-value\x00"}
    assert "super-secret-value" not in " ".join(_errors(spec))

    spec = copy.deepcopy(valid_spec)
    spec["env"] = {"OK": "good"}
    assert _errors(spec) == []

    spec = copy.deepcopy(valid_spec)
    spec["env"] = {f"KEY_{i}": "x" * 4000 for i in range(10)}
    assert any("合計" in e for e in _errors(spec))


def test_sidecar_validation(valid_spec):
    good_sidecar = {
        "name": "db",
        "image": "postgres:16",
        "env": {"POSTGRES_PASSWORD": "secret", "N": 1, "FLAG": True},
        "volumes": [{"name": "data", "target": "/var/lib/postgresql/data"}],
        "memory": "512m",
        "cpus": 0.5,
        "pids": 256,
        "command": ["postgres", "-c", "fsync=off"],
    }
    spec = copy.deepcopy(valid_spec)
    spec["sidecars"] = [good_sidecar]
    assert _errors(spec) == []

    def bad(mutator, needle):
        sidecar = copy.deepcopy(good_sidecar)
        mutator(sidecar)
        spec = copy.deepcopy(valid_spec)
        spec["sidecars"] = [sidecar]
        errors = _errors(spec)
        assert errors, needle
        assert any(needle in e for e in errors), (needle, errors)

    bad(lambda s: s.update(name="Bad_Name"), "name")
    bad(lambda s: s.update(name=""), "name")
    bad(lambda s: s.update(image=""), "image")
    bad(lambda s: s.update(image="../evil"), "image")
    bad(lambda s: s.update(env={"LLM_API_KEY": "x"}), "LLM_")
    bad(lambda s: s.update(env={"X": 1.5}), "値")
    bad(lambda s: s.update(volumes="nope"), "volumes")
    bad(lambda s: s.update(volumes=[{"name": "Bad", "target": "/data"}]), "volumes.name")
    bad(lambda s: s.update(volumes=[{"name": "data", "target": "relative"}]), "volumes.target")
    bad(lambda s: s.update(volumes=[{"name": "data", "target": "/"}]), "volumes.target")
    bad(lambda s: s.update(volumes=[{"name": "data", "target": "/a/../b"}]), "volumes.target")
    bad(
        lambda s: s.update(
            volumes=[
                {"name": "data", "target": "/data"},
                {"name": "data", "target": "/other"},
            ]
        ),
        "duplicate" if False else "重複",
    )
    bad(lambda s: s.update(memory="abc"), "memory")
    bad(lambda s: s.update(memory="1m"), "memory")
    bad(lambda s: s.update(cpus=0.05), "cpus")
    bad(lambda s: s.update(cpus=True), "cpus")
    bad(lambda s: s.update(pids=31), "pids")
    bad(lambda s: s.update(pids=1_000_001), "pids")
    bad(lambda s: s.update(pids=True), "pids")
    bad(lambda s: s.update(command=""), "command")
    bad(lambda s: s.update(command=[]), "command")
    bad(lambda s: s.update(command=["ok", ""]), "command")
    bad(lambda s: s.update(command=123), "command")

    spec = copy.deepcopy(valid_spec)
    spec["sidecars"] = [good_sidecar, copy.deepcopy(good_sidecar)]
    assert any("重複" in e for e in _errors(spec))

    spec = copy.deepcopy(valid_spec)
    spec["sidecars"] = "not-a-list"
    assert _errors(spec)


def test_top_level_field_validation(valid_spec):
    spec = copy.deepcopy(valid_spec)
    spec["id"] = "Bad_ID"
    assert _errors(spec)
    spec = copy.deepcopy(valid_spec)
    spec["name"] = "   "
    assert _errors(spec)
    spec = copy.deepcopy(valid_spec)
    spec["description"] = "x" * 201
    assert _errors(spec)
    spec = copy.deepcopy(valid_spec)
    spec["image"] = "../evil"
    assert _errors(spec)
    spec = copy.deepcopy(valid_spec)
    spec["image"] = ""
    assert _errors(spec) == []


def test_normalize_has_no_side_effects_and_only_adds_defaults():
    original = {"ports": [{"name": "OpenCode", "container": 4096, "offset": 0}], "env": "bad"}
    snapshot = copy.deepcopy(original)
    result = templates_repo._normalize("demo", original)
    assert original == snapshot  # deep-copied; input untouched
    assert result is not original
    assert result["id"] == "demo"
    assert result["name"] == "demo"
    assert result["description"] == ""
    assert result["image"] == "devhub/demo:latest"
    assert result["sidecars"] == []
    # Bad values are preserved for validate_spec to report, not coerced away.
    assert result["env"] == "bad"
    assert result["ports"] == original["ports"]
    assert result["ports"] is not original["ports"]
    result["ports"][0]["name"] = "Changed"
    assert original["ports"][0]["name"] == "OpenCode"


def test_load_templates_skips_invalid_and_reports_errors(cfg, tmp_path):
    directory = tmp_path / "custom-templates"
    write_template(directory, "good", {"id": "good", "name": "Good", "ports": [
        {"name": "OpenCode", "container": 4096, "offset": 0},
        {"name": "Web", "container": 5173, "offset": 1},
    ], "sidecars": []})
    bad_ports = directory / "bad" / "template.json"
    bad_ports.parent.mkdir(parents=True)
    bad_ports.write_text(json.dumps({"id": "bad", "name": "Bad", "ports": []}), encoding="utf-8")
    broken = directory / "broken" / "template.json"
    broken.parent.mkdir(parents=True)
    broken.write_text("{not json", encoding="utf-8")
    duplicate = directory / "zz-dup" / "template.json"
    duplicate.parent.mkdir(parents=True)
    duplicate.write_text(
        json.dumps({"id": "good", "name": "Duplicate", "ports": [
            {"name": "OpenCode", "container": 4096, "offset": 0}
        ]}),
        encoding="utf-8",
    )

    templates, errors = templates_repo.load_templates_report(directory)
    assert set(templates) == {"good"}
    assert templates["good"]["ports"][1]["offset"] == 1
    ids = {entry["id"] for entry in errors}
    assert {"bad", "broken"} <= ids
    assert all(entry["source"] == "file" for entry in errors)

    collected: list[dict] = []
    loaded = templates_repo.load_templates(directory, errors=collected)
    assert set(loaded) == {"good"}
    assert len(collected) == len(errors)


def test_db_override_applies_and_invalid_override_falls_back(cfg, tmp_path):
    directory = tmp_path / "custom-templates"
    write_template(directory, "good", {"id": "good", "name": "File Good", "ports": [
        {"name": "OpenCode", "container": 4096, "offset": 0},
        {"name": "Web", "container": 5173, "offset": 1},
    ], "sidecars": [], "env": {"FILE_ONLY": "1"}})

    # Valid override replaces the file definition.
    db.upsert_template_spec(
        "good",
        {
            "id": "good",
            "name": "DB Good",
            "description": "from db",
            "image": "devhub/good:latest",
            "ports": [
                {"name": "OpenCode", "container": 4096, "offset": 0},
                {"name": "Web", "container": 5173, "offset": 1},
            ],
            "sidecars": [],
            "env": {"DB_VAR": "yes"},
            "custom": {"kept": True},
        },
    )
    templates, errors = templates_repo.load_templates_report(directory)
    assert errors == []
    assert templates["good"]["name"] == "DB Good"
    assert templates["good"]["env"] == {"DB_VAR": "yes"}
    assert templates["good"]["custom"] == {"kept": True}

    # Invalid override is reported and the file definition remains active.
    db.upsert_template_spec("good", {"id": "good", "name": "Bad", "ports": []})
    templates, errors = templates_repo.load_templates_report(directory)
    assert templates["good"]["name"] == "File Good"
    assert any(entry["id"] == "good" and entry["source"] == "db" for entry in errors)

    # Mismatched id and corrupt JSON are also rejected.
    db.upsert_template_spec("good", {"id": "other", "name": "Mismatch", "ports": [
        {"name": "OpenCode", "container": 4096, "offset": 0}
    ]})
    with db.connect() as conn:
        conn.execute("UPDATE templates SET spec = '{bad' WHERE id = 'good'")
    templates, errors = templates_repo.load_templates_report(directory)
    assert templates["good"]["name"] == "File Good"
    assert any(entry["source"] == "db" for entry in errors)


def test_host_ports_and_preview_span(valid_spec):
    template = templates_repo._normalize("demo", valid_spec)
    template["ports"][1]["offset"] = 3
    ports = templates_repo.host_ports(template, 31000)
    assert ports[0]["host"] == 31000
    assert ports[0]["container"] == 4096
    assert ports[1]["host"] == 31003
    assert ports[1]["container"] == 31003
    assert templates_repo.preview_span(template) == 3
    only_opencode = {"ports": [{"name": "OpenCode", "container": 4096, "offset": 0}]}
    assert templates_repo.preview_span(only_opencode) == 1


def test_admin_template_env_save_and_error_raw(cfg, client):
    login_ok(client)
    page = client.get("/admin/templates?editing=react-vite-fastapi")
    assert page.status_code == 200
    token = current_csrf(client, "/admin/templates")

    env_text = '{"NODE_ENV": "development", "FEATURE_FLAG": "on"}'
    saved = client.post(
        "/admin/templates",
        data={
            "csrf": token,
            "template_id": "react-vite-fastapi",
            "name": "React + Vite + FastAPI",
            "description": "with env",
            "image": "devhub/react-vite-fastapi:latest",
            "ports_name": ["OpenCode", "Web", "API"],
            "ports_container": ["4096", "5173", "8000"],
            "ports_offset": ["0", "1", "2"],
            "sidecars_json": "[]",
            "env_json": env_text,
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303, saved.text[:500]
    spec = db.list_template_specs()["react-vite-fastapi"]
    assert spec["env"] == {"NODE_ENV": "development", "FEATURE_FLAG": "on"}
    edit_page = client.get("/admin/templates?editing=react-vite-fastapi")
    assert edit_page.status_code == 200
    assert "NODE_ENV" in edit_page.text
    assert "FEATURE_FLAG" in edit_page.text
    # Saved template is loaded into app state with env intact.
    assert client.app.state.templates_map["react-vite-fastapi"]["env"]["FEATURE_FLAG"] == "on"

    # Invalid env key: error page re-renders the raw textarea value and does not save.
    bad_env = '{"LLM_API_KEY": "secret-should-not-echo", "OK": "1"}'
    failed = client.post(
        "/admin/templates",
        data={
            "csrf": token,
            "template_id": "react-vite-fastapi",
            "name": "React + Vite + FastAPI",
            "description": "bad env",
            "image": "devhub/react-vite-fastapi:latest",
            "ports_name": ["OpenCode", "Web", "API"],
            "ports_container": ["4096", "5173", "8000"],
            "ports_offset": ["0", "1", "2"],
            "sidecars_json": "[]",
            "env_json": bad_env,
        },
        follow_redirects=False,
    )
    assert failed.status_code == 200
    assert "予約されている環境変数名" in failed.text
    # The raw JSON is returned to the textarea so the user does not lose input.
    assert "LLM_API_KEY" in failed.text
    assert "secret-should-not-echo" in failed.text
    assert db.list_template_specs()["react-vite-fastapi"]["env"] == {
        "NODE_ENV": "development",
        "FEATURE_FLAG": "on",
    }

    # Invalid JSON sidecars keeps raw input and reports an error.
    bad_sidecars = '[{"name": "db", '
    failed_sidecars = client.post(
        "/admin/templates",
        data={
            "csrf": token,
            "template_id": "react-vite-fastapi",
            "name": "React + Vite + FastAPI",
            "description": "bad sidecars",
            "image": "devhub/react-vite-fastapi:latest",
            "ports_name": ["OpenCode"],
            "ports_container": ["4096"],
            "ports_offset": ["0"],
            "sidecars_json": bad_sidecars,
            "env_json": "{}",
        },
        follow_redirects=False,
    )
    assert failed_sidecars.status_code == 200
    assert "sidecars JSON" in failed_sidecars.text
    assert "db" in failed_sidecars.text

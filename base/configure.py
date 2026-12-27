#!/usr/bin/env python3
"""Generate the per-workspace OpenCode config from environment variables."""

import json
import os
import re
import subprocess
from pathlib import Path


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# Markers of the block DevHub owns inside the workspace's AGENTS.md.
DEVHUB_BEGIN = "<!-- BEGIN DEVHUB -->"
DEVHUB_END = "<!-- END DEVHUB -->"

OPENCODE_PORT = 4096


def parse_ports(raw: str) -> list[tuple[str, int, int]]:
    """Parse DEVHUB_PORTS ("Name:container:host|...") into port rows."""
    rows: list[tuple[str, int, int]] = []
    for item in raw.split("|"):
        parts = item.split(":")
        if len(parts) != 3:
            continue
        name, container, host = parts[0].strip(), parts[1].strip(), parts[2].strip()
        try:
            rows.append((name or f"port {container}", int(container), int(host)))
        except ValueError:
            continue
    return rows


def project_ports(project_dir: Path) -> list[tuple[str, int, int]] | None:
    """Preview ports from the project's .devhub.json as (name, container, host).

    Spec 13.3: preview container and host port are the same number, and
    .devhub.json (written by the portal) is the single source of truth. The
    OpenCode row keeps its real container port so the block can name the
    published OpenCode URL. Returns None when the file is absent so callers
    fall back to DEVHUB_PORTS.
    """
    try:
        data = json.loads((project_dir / ".devhub.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    rows: list[tuple[str, int, int]] = []
    opencode = data.get("opencode") or {}
    try:
        host_port = int(opencode.get("host", OPENCODE_PORT))
    except (TypeError, ValueError):
        host_port = OPENCODE_PORT
    rows.append(("OpenCode", OPENCODE_PORT, host_port))
    for name, value in (data.get("ports") or {}).items():
        try:
            port = int(value)
        except (TypeError, ValueError):
            continue
        if port > 0:
            rows.append((str(name), port, port))
    rows.sort(key=lambda row: row[2])
    return rows


def ensure_git(project_dir: Path) -> None:
    """Every project is its own repository (spec 13.1)."""
    if (project_dir / ".git").exists():
        return
    try:
        subprocess.run(
            ["git", "init", "-q", "--initial-branch=main", str(project_dir)],
            check=False,
        )
    except OSError:
        pass


def current_branch(workspace: Path) -> str:
    """Branch name from .git/HEAD, or "" when detached or unreadable."""
    try:
        head = (workspace / ".git" / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return head.removeprefix("ref: refs/heads/") if head.startswith("ref: refs/heads/") else ""


def project_env_keys(project_dir: Path) -> list[str]:
    """Env var names the portal injects for this project (values are not here)."""
    try:
        data = json.loads((project_dir / ".devhub.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    keys = data.get("env_keys") or []
    return [k for k in keys if isinstance(k, str)]


def git_auth_lines() -> str:
    """Describe portal-managed Git auth without ever reading secret files."""
    home = Path(os.environ.get("HOME", "/home/dev"))
    state_path = home / ".config" / "devhub" / "git" / "state.json"
    creds: list[tuple[str, str]] = []
    gh_hosts: list[str] = []
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        for item in state.get("credentials") or []:
            host = str(item.get("host") or "")
            kind = str(item.get("kind") or "")
            if host and kind in {"pat", "ssh"}:
                creds.append((host, kind))
        gh_hosts = [str(h) for h in state.get("gh_hosts") or [] if h]
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    env_hosts = env("DEVHUB_GIT_HOSTS")
    if env_hosts:
        for item in env_hosts.split(","):
            host = item.strip()
            if host:
                creds.append((host, "env"))
    if not creds and not gh_hosts:
        return ""
    # De-duplicate while keeping order.
    seen: set[tuple[str, str]] = set()
    unique = []
    for host, kind in creds:
        if (host, kind) not in seen:
            seen.add((host, kind))
            unique.append((host, kind))
    hosts_text = "・".join(
        f"{host} ({'HTTPS' if kind == 'pat' else ('SSH' if kind == 'ssh' else '環境変数')})"
        for host, kind in unique
    )
    lines = ["", "## Git 認証", ""]
    if hosts_text:
        lines.append(
            f"- ユーザーが登録した Git 認証情報が設定済み: {hosts_text}。"
            " HTTPS は git credential helper、SSH は `~/.ssh/config` で設定済みなので、"
            "`git clone` / `git fetch` / `git pull` / `git push` は通常手順でよい。"
        )
    github_available = any(
        h == "github.com" or h.endswith(".github.com") for h in gh_hosts
    ) or any(host == "github.com" for host, _ in unique)
    if github_available:
        lines.append(
            "- GitHub では `gh` CLI が利用できる(`gh auth status` で確認)。"
            "PR の作成は `gh pr create` を使う。"
        )
    lines.extend(
        [
            "- `~/.config/git/devhub-credentials`・`~/.ssh/devhub_*`・`~/.config/gh/hosts.yml` は秘密情報を含む。"
            "`cat`・ログ出力・コミット・画面への貼り付けをしない。",
            "- `git push` と PR 作成(`gh pr create`)は、ユーザーが明示的に依頼したときだけ行う。",
        ]
    )
    return "\n".join(lines) + "\n"


def devhub_block(workspace: Path) -> str:
    container = env("DEVHUB_CONTAINER", "devhub-workspace")
    host = env("DEVHUB_PUBLIC_HOST", "localhost")
    ports = project_ports(workspace) or parse_ports(env("DEVHUB_PORTS"))
    rows = "\n".join(
        f"| {name} | `{container_port}` | <http://{host}:{host_port}> |"
        for name, container_port, host_port in ports
    )
    env_keys = project_env_keys(workspace)
    env_line = ""
    if env_keys:
        names = "・".join(f"`{k}`" for k in env_keys)
        env_line = (
            f"\n- DevHub が環境変数 {names} をこのコンテナに注入している。値はどこにも表示されない;"
            " 外部 API キーなどはこれらの環境変数として読み、ファイルやコミットに書かない。\n"
        )
    branch = current_branch(workspace)
    if branch:
        git_start = f"`{workspace}` は git リポジトリ(現在のブランチ `{branch}`)。"
    elif (workspace / ".git").exists():
        git_start = f"`{workspace}` は git リポジトリだが HEAD がブランチを指していない。`git status` で状態を確認してから作業する。"
    else:
        git_start = f"`{workspace}` はまだ git リポジトリではない。最初に `git init -b main` する。"
    siblings = ""
    if workspace.parent.name == "projects":
        siblings = (
            "\n- このコンテナには他のプロジェクトもある(`/home/dev/workspace` と `/home/dev/projects/*`)。\n"
            "  上の表はあなた专属のポートだけ。他のプロジェクトのディレクトリやポートには触らない。\n"
        )
    return f"""{DEVHUB_BEGIN} DevHub がプロジェクト起動ごとにこのブロックを書き換えます。ブロックの外は自由に編集してよい。

# このプロジェクトについて

あなたは DevHub の Docker コンテナ `{container}` の中(Linux、ユーザー `dev`)で作業している。
プロジェクトディレクトリは `{workspace}`。あなたが実行するコマンドはすべてこのコンテナの中で動く。
`/home/dev` は永続 volume なので、ファイルはここに置けば再起動後も残る。
{siblings}{env_line}
## 画面の見せ方(重要)

ユーザーのブラウザはあなたの `localhost` / `127.0.0.1` に到達できない。コンテナのポートは DevHub が下の URL に公開している。

| 名前 | コンテナ内ポート | ユーザーが見る URL |
|---|---|---|
{rows}

- 開発サーバーは上の表のポートでのみ待ち受けさせること。`5173` / `3000` / `8000` をそのまま使わない。
  起動コマンドは `devhub-port <名前>` でポートを取得する(`make api` / `make web` がそうしている)。
- 開発サーバーを起動したら、必ず上の公開 URL を提示する。`http://localhost:5173` のようなローカル URL をユーザーに開かせない。
- サーバーは `0.0.0.0` にバインドする(`uvicorn --host 0.0.0.0`、`npm run dev -- --host 0.0.0.0`)。`localhost` 限定だと公開 URL 経由で開けない。公開ポートはコンテナ内ポートと同じ番号。
- 動作確認は自分で行う。`curl -s http://127.0.0.1:<コンテナ内ポート>/...` で応答を確認してから報告する。
- 表の OpenCode 行は DevHub が開く画面なので、あなたが触ったり案内したりしない。

## セッション内で完結させる

- インストール・サーバー起動・動作確認をユーザーに依頼しない。あなたがコンテナ内で実行する。
- 長時間走るサーバーは裏で動かす(`nohup make web > /tmp/web.log 2>&1 &`)。起動を待ってセッションを止めるのではなく、裏で走らせてから次の作業へ進む。ログは `/tmp` に置く。
- 起動コマンドはリポジトリの `Makefile` や `package.json` のスクリプトから選ぶ(`make api` / `make web` など)。
- ファイルは `/home/dev` 以下にだけ書く。ホストマシンや Windows のパスには書かない。

## git

- {git_start} コミットの身元(`user.name` / `user.email`)は設定済みなので `git commit` はそのまま動く。
- 着手したら最初に雛形をコミットし(`git add -A && git commit -m "初期テンプレート"`)、以降は機能が動くようになった地点ごとに `git add -A && git commit -m "<何をしたか: なぜ>"` で区切る。1セッションで複数コミットしてよい。
- コミットメッセージは日本語でよい。1行目は命令形で要約し、必要なら空行を挟んで本文を書く。
- `git push`、`commit --amend`、`reset --hard`、`rebase` など履歴を書き換える操作は、ユーザーが明示的に頼んだときだけ。
- `.env`、パスワード、APIキーをコミットしない。秘密がファイルに現れたら `.gitignore` に追加してから作業する。
{git_auth_lines()}{DEVHUB_END}
"""


def write_agents_md(workspace: Path) -> None:
    """Refresh the DevHub block in AGENTS.md, keeping everything the user wrote."""
    workspace.mkdir(parents=True, exist_ok=True)
    path = workspace / "AGENTS.md"
    block = devhub_block(workspace)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    rest = existing
    if DEVHUB_BEGIN in existing:
        head, _, tail = existing.partition(DEVHUB_BEGIN)
        _, closed, after = tail.partition(DEVHUB_END)
        # An unterminated block is DevHub's own text too: drop it instead of
        # stacking a second copy on top of it.
        rest = (head + after).strip() if closed else head.strip()
    body = block if not rest else f"{block}\n{rest}\n"
    path.write_text(body, encoding="utf-8")
    print(f"wrote {path}")


def _bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"true", "1", "yes", "on"}:
        return True
    if text in {"false", "0", "no", "off"}:
        return False
    return default


def _int(value, default: int, low: int, high: int) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return number if low <= number <= high else default


MAX_REASONING_EFFORTS = 8
DEFAULT_REASONING_EFFORTS = ("low", "medium", "high")
REASONING_EFFORT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def normalize_reasoning_efforts(raw) -> list[str]:
    """Normalize effort levels from a list or comma-separated env value."""
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        items = [str(item) for item in raw if item is not None]
    else:
        return []
    efforts: list[str] = []
    seen: set[str] = set()
    for item in items:
        effort = item.strip().lower()
        if not effort or effort in seen or not REASONING_EFFORT_RE.fullmatch(effort):
            continue
        seen.add(effort)
        efforts.append(effort)
        if len(efforts) >= MAX_REASONING_EFFORTS:
            break
    return efforts


def parse_models(raw: str) -> list[dict]:
    """Parse LLM_MODELS JSON into validated per-model config entries."""
    if not raw.strip():
        return []
    try:
        items = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    models: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if (
            not model_id
            or len(model_id) > 256
            or model_id in seen
            or any(ord(ch) < 32 or ord(ch) == 127 or ch == "#" for ch in model_id)
        ):
            continue
        seen.add(model_id)
        reasoning = _bool(item.get("reasoning"), False)
        efforts = normalize_reasoning_efforts(item.get("reasoning_efforts"))
        if reasoning and not efforts:
            efforts = list(DEFAULT_REASONING_EFFORTS)
        models.append(
            {
                "id": model_id,
                "name": str(item.get("name") or "").strip() or model_id,
                "context": _int(item.get("context"), 32768, 1024, 1048576),
                "output": _int(item.get("output"), 8192, 256, 262144),
                "tools": _bool(item.get("tools"), True),
                "reasoning": reasoning,
                "reasoning_efforts": efforts,
                "vision": _bool(item.get("vision"), False),
            }
        )
        if len(models) >= 64:
            break
    return models


def main() -> None:
    home = Path(os.environ.get("HOME", "/home/dev"))
    config_dir = home / ".config" / "opencode"
    config_dir.mkdir(parents=True, exist_ok=True)
    # Global skill discovery path: portal-managed shared skills are synced here.
    (config_dir / "skills").mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "opencode.json"
    workspace = home / "workspace"

    base_url = env("LLM_BASE_URL").rstrip("/")
    model_id = env("LLM_MODEL_ID", "coder") or "coder"
    model_name = env("LLM_MODEL_NAME", model_id) or model_id
    api_key = env("LLM_API_KEY")
    models = parse_models(os.environ.get("LLM_MODELS", ""))
    if not models:
        # Backward compatibility with single-model environments / old portal.
        reasoning = _bool(env("LLM_REASONING", "false"), False)
        efforts = normalize_reasoning_efforts(env("LLM_REASONING_EFFORTS", ""))
        if reasoning and not efforts:
            efforts = list(DEFAULT_REASONING_EFFORTS)
        models = [
            {
                "id": model_id,
                "name": model_name,
                "context": _int(env("LLM_CONTEXT", "32768"), 32768, 1024, 1048576),
                "output": _int(env("LLM_OUTPUT", "8192"), 8192, 256, 262144),
                "tools": _bool(env("LLM_TOOLS", "true"), True),
                "reasoning": reasoning,
                "reasoning_efforts": efforts,
                "vision": _bool(env("LLM_VISION", "false"), False),
            }
        ]

    config: dict = {"$schema": "https://opencode.ai/config.json"}

    if base_url:
        settings: dict = {"baseURL": base_url}
        provider_models: dict = {}
        for model in models:
            capabilities: dict = {
                "tools": model["tools"],
                "input": ["text", "image"] if model["vision"] else ["text"],
                "output": ["text"],
            }
            if model["reasoning"]:
                reasoning_cap: dict = {"supported": True}
                if model["reasoning_efforts"]:
                    reasoning_cap["effort"] = model["reasoning_efforts"]
                capabilities["reasoning"] = reasoning_cap
            else:
                # Explicit false: OpenCode otherwise assumes an omitted
                # reasoning capability supports low/medium/high.
                capabilities["reasoning"] = {"supported": False}
            provider_models[model["id"]] = {
                "name": model["name"],
                "modelID": model["id"],
                "capabilities": capabilities,
                "limit": {
                    "context": model["context"],
                    "output": model["output"],
                },
            }
        provider: dict = {
            "name": env("LLM_PROVIDER_NAME", "Local LLM"),
            "package": "@opencode/ai/providers/openai-compatible",
            "settings": settings,
            "models": provider_models,
        }
        discovery = env("LLM_MODEL_DISCOVERY", "openai").lower()
        if discovery in {"openai", "litellm"}:
            # Gateway model discovery lists every model the proxy publishes;
            # explicit models above win for capabilities and limits.
            provider["discovery"] = {"format": discovery}
        if api_key:
            provider["env"] = ["LLM_API_KEY"]
            settings["apiKey"] = "{env:LLM_API_KEY}"
        default_model = model_id if model_id in provider_models else next(iter(provider_models))
        config["providers"] = {"local": provider}
        config["model"] = f"local/{default_model}"
        if env("LLM_LOCAL_ONLY", "true").lower() == "true":
            # Hide the built-in providers so users cannot reach external models.
            config["enabled_providers"] = ["local"]

    config_path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n")
    print(f"wrote {config_path}")
    # Default project + every extra project the portal provisioned (spec 13.1).
    for project_dir in project_dirs(home):
        ensure_git(project_dir)
        write_agents_md(project_dir)


def project_dirs(home: Path) -> list[Path]:
    dirs = [home / "workspace"]
    extra = home / "projects"
    if extra.is_dir():
        dirs.extend(
            sorted(p for p in extra.iterdir() if p.is_dir() and (p / ".devhub.json").exists())
        )
    return dirs


if __name__ == "__main__":
    main()

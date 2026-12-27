"""Runtime configuration for the DevHub portal."""

from __future__ import annotations

import os
import secrets
from pathlib import Path


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _data_dir() -> Path:
    candidates = [Path(os.environ.get("DEVHUB_DATA_DIR", "/data")), Path.cwd() / "data"]
    for path in candidates:
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return path
        except OSError:
            continue
    raise RuntimeError("no writable data directory; set DEVHUB_DATA_DIR")


class Config:
    def __init__(self) -> None:
        self.PUBLIC_HOST = os.environ.get("DEVHUB_PUBLIC_HOST", "").strip()
        self.PORTAL_PORT = _int("PORTAL_PORT", 8090)
        self.DATA_DIR = _data_dir()
        self.DB_PATH = self.DATA_DIR / "portal.db"
        self.SECRET_FILE = self.DATA_DIR / "session-secret"
        self.SECRETS_KEY_FILE = Path(
            os.environ.get("DEVHUB_SECRETS_KEY_FILE", str(self.DATA_DIR / "secrets-key"))
        )
        self.BACKUP_DIR = Path(
            os.environ.get("DEVHUB_BACKUP_DIR", str(self.DATA_DIR / "backups"))
        )
        self.BACKUP_HELPER_IMAGE = os.environ.get("DEVHUB_BACKUP_HELPER_IMAGE", "devhub/base:latest")
        self.BACKUP_MIN_FREE_BYTES = _int("DEVHUB_BACKUP_MIN_FREE_BYTES", 512 * 1024 * 1024)
        self.METRICS_TOKEN = os.environ.get("DEVHUB_METRICS_TOKEN", "").strip()
        self.TEMPLATES_DIR = Path(os.environ.get("DEVHUB_TEMPLATES_DIR", "/templates"))

        self.ADMIN_USERNAME = os.environ.get("DEVHUB_ADMIN_USER", "admin").strip() or "admin"
        self.ADMIN_PASSWORD = os.environ.get("DEVHUB_ADMIN_PASSWORD", "")
        self.ADMIN_DISPLAY_NAME = os.environ.get("DEVHUB_ADMIN_NAME", "Administrator")

        self.WORKSPACE_PORT_BASE = _int("WORKSPACE_PORT_BASE", 30000)
        self.WORKSPACE_SLOT_STRIDE = _int("WORKSPACE_SLOT_STRIDE", 10)
        self.WORKSPACE_MEMORY = os.environ.get("WORKSPACE_MEMORY", "2560m")
        self.WORKSPACE_CPUS = _float("WORKSPACE_CPUS", 1.5)
        self.WORKSPACE_PIDS = _int("WORKSPACE_PIDS", 1024)
        self.WORKSPACE_START_TIMEOUT = _int("WORKSPACE_START_TIMEOUT", 90)
        self.IDLE_MINUTES = _int("IDLE_MINUTES", 60)
        self.MAX_RUNNING_WORKSPACES = _int("MAX_RUNNING_WORKSPACES", 8)

        self.LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "").strip()
        self.LLM_MODEL_ID = os.environ.get("LLM_MODEL_ID", "coder").strip() or "coder"
        self.LLM_MODEL_NAME = os.environ.get("LLM_MODEL_NAME", "").strip()
        self.LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
        self.LLM_CONTEXT = os.environ.get("LLM_CONTEXT", "32768")
        self.LLM_OUTPUT = os.environ.get("LLM_OUTPUT", "8192")
        self.LLM_PROVIDER_NAME = os.environ.get("LLM_PROVIDER_NAME", "Local LLM")
        self.LLM_TOOLS = os.environ.get("LLM_TOOLS", "true")
        self.LLM_REASONING = os.environ.get("LLM_REASONING", "false")
        self.LLM_REASONING_EFFORTS = os.environ.get("LLM_REASONING_EFFORTS", "")
        self.LLM_VISION = os.environ.get("LLM_VISION", "false")
        self.LLM_LOCAL_ONLY = os.environ.get("LLM_LOCAL_ONLY", "true")
        self.LLM_MODELS = os.environ.get("LLM_MODELS", "").strip()
        discovery = os.environ.get("LLM_MODEL_DISCOVERY", "openai").strip().lower()
        self.LLM_MODEL_DISCOVERY = (
            discovery if discovery in {"off", "openai", "litellm"} else "openai"
        )

    def session_secret(self) -> str:
        env = os.environ.get("SESSION_SECRET", "").strip()
        if env:
            return env
        path = self.SECRET_FILE
        if path.exists():
            existing = path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        path.parent.mkdir(parents=True, exist_ok=True)
        secret = secrets.token_urlsafe(48)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        try:
            fd = os.open(str(path), flags, 0o600)
        except FileExistsError:
            existing = path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
            # Empty/corrupt file: replace it atomically below.
            temp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
            fd = os.open(str(temp), flags, 0o600)
            try:
                os.write(fd, secret.encode("ascii"))
            finally:
                os.close(fd)
            try:
                os.chmod(temp, 0o600)
            except OSError:
                pass
            os.replace(temp, path)
            return secret
        try:
            os.write(fd, secret.encode("ascii"))
        finally:
            os.close(fd)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return secret


settings = Config()

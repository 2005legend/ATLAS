"""Settings from the environment. Secrets are file paths, never values."""
from __future__ import annotations

import os
from datetime import timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def num(name: str, default: float) -> float:
    try:
        return float(env(name, str(default)))
    except ValueError:
        return default


def enabled() -> bool:
    return env("MISSION_ENABLED") == "1"


def tz():
    try:
        return ZoneInfo(env("MISSION_TIMEZONE", "Asia/Kolkata"))
    except ZoneInfoNotFoundError:      # Windows without tzdata
        return timezone(timedelta(hours=5, minutes=30))


def secret_file(name: str, default: str = "") -> Path | None:
    raw = env(name, default)
    return Path(raw) if raw else None


def read_secret(path: Path | None) -> str:
    try:
        return path.read_text(encoding="utf-8").strip() if path else ""
    except OSError:
        return ""


def code_dir() -> Path:
    """Read-only snapshot of the repository, for the planner."""
    return Path(env("MISSION_CODE_DIR") or Path(env("ENG_ROOT", "/data/eng")) / "code")


def owner() -> str:
    return env("MISSION_OWNER", "Owner")

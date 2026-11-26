"""
Configuration loader for job-apply-mcp.

Reads and writes ~/.job-apply-mcp/config.json which stores:
  - resume_path        : absolute path to the resume PDF
  - name               : candidate full name
  - email              : candidate email
  - phone              : candidate phone number
  - location           : candidate location string
  - experience_years   : integer
  - credentials        : per-platform login details (optional)
"""

from __future__ import annotations

import json
import os
import platform
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

APP_DIR = Path.home() / ".job-apply-mcp"
CONFIG_PATH = APP_DIR / "config.json"
SESSIONS_DIR = APP_DIR / "sessions"

DEFAULT_CONFIG: dict[str, Any] = {
    "resume_path": "",
    "name": "",
    "email": "",
    "phone": "",
    "location": "India",
    "experience_years": 3,
    "browser": {"headless": False},
    "search": {"default_location": "India", "save_min_score": 0.50},
    "database": {
        "host": "127.0.0.1",
        "port": 3306,
        "name": "job_apply_mcp",
        "user": "root",
        "password": "",
        "ssl_disabled": True,
    },
    "credentials": {
        "linkedin": {"email": "", "password": ""},
        "naukri": {"email": "", "password": ""},
        "wellfound": {"email": "", "password": ""},
        "indeed": {"email": "", "password": ""},
        "hirist": {"email": "", "password": ""},
    },
}


def _chmod_private(path: Path, mode: int) -> None:
    try:
        path.chmod(mode)
    except PermissionError:
        # Read-only/sandboxed diagnostics may inspect an existing config.
        # Runtime writes still create private files before this best-effort
        # hardening step.
        pass


@dataclass
class AppConfig:
    resume_path: str = ""
    name: str = ""
    email: str = ""
    phone: str = ""
    location: str = "India"
    experience_years: int = 3
    credentials: dict[str, dict[str, str]] = field(default_factory=dict)
    autofill: dict[str, Any] = field(default_factory=dict)
    browser: dict[str, Any] = field(default_factory=dict)
    search: dict[str, Any] = field(default_factory=dict)
    database: dict[str, Any] = field(default_factory=dict)

    @property
    def resume_exists(self) -> bool:
        return bool(self.resume_path) and Path(self.resume_path).is_file()

    @property
    def headless(self) -> bool:
        """Allow JOB_APPLY_HEADLESS to override the JSON browser setting."""
        override = os.getenv("JOB_APPLY_HEADLESS")
        if override is not None:
            return override.strip().lower() in {"1", "true", "yes", "on"}
        return bool(self.browser.get("headless", False))


def ensure_dirs() -> None:
    """Create the app directory and sessions sub-directory if missing."""
    APP_DIR.mkdir(parents=True, exist_ok=True)
    _chmod_private(APP_DIR, 0o700)
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    _chmod_private(SESSIONS_DIR, 0o700)
    if CONFIG_PATH.exists():
        _chmod_private(CONFIG_PATH, 0o600)


def _write_config(data: dict[str, Any]) -> None:
    """Atomically persist private profile and credential configuration."""
    ensure_dirs()
    temporary = CONFIG_PATH.with_name(f".{CONFIG_PATH.name}.tmp")
    temporary.write_text(json.dumps(data, indent=2))
    _chmod_private(temporary, 0o600)
    os.replace(temporary, CONFIG_PATH)
    _chmod_private(CONFIG_PATH, 0o600)


def load_config() -> AppConfig:
    """Load config from disk, creating defaults if file is absent."""
    ensure_dirs()
    if not CONFIG_PATH.exists():
        _write_config(DEFAULT_CONFIG)
    raw = json.loads(CONFIG_PATH.read_text())
    return AppConfig(
        resume_path=raw.get("resume_path", ""),
        name=raw.get("name", ""),
        email=raw.get("email", ""),
        phone=raw.get("phone", ""),
        location=raw.get("location", "India"),
        experience_years=raw.get("experience_years", 3),
        credentials=raw.get("credentials", {}),
        autofill=raw.get("autofill", {}),
        browser=raw.get("browser", {}),
        search=raw.get("search", {}),
        database=raw.get("database", {}),
    )


def save_config(config: AppConfig) -> None:
    """Persist the current config to disk."""
    ensure_dirs()
    data = {
        "resume_path": config.resume_path,
        "name": config.name,
        "email": config.email,
        "phone": config.phone,
        "location": config.location,
        "experience_years": config.experience_years,
        "credentials": config.credentials,
        "autofill": config.autofill,
        "browser": config.browser,
        "search": config.search,
        "database": config.database,
    }
    _write_config(data)


def get_user_agent() -> str:
    """Return a Firefox user-agent string matching the current OS."""
    os_name = platform.system()
    if os_name == "Windows":
        return (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) "
            "Gecko/20100101 Firefox/128.0"
        )
    elif os_name == "Darwin":
        return (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:128.0) "
            "Gecko/20100101 Firefox/128.0"
        )
    else:
        return (
            "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) "
            "Gecko/20100101 Firefox/128.0"
        )

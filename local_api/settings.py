from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import URL

from config import APP_DIR, _chmod_private, load_config


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _load_or_create_secret() -> str:
    if value := os.getenv("JOB_APPLY_API_SECRET"):
        return value
    APP_DIR.mkdir(parents=True, exist_ok=True)
    _chmod_private(APP_DIR, 0o700)
    path = APP_DIR / ".api_secret"
    if not path.exists():
        path.write_text(secrets.token_urlsafe(48))
        path.chmod(0o600)
    return path.read_text().strip()


def ensure_runtime_dirs() -> None:
    """Create private runtime storage when the application actually starts.

    Keeping this out of module import makes schema tools and unit tests safe to
    import without writing to the user's home directory.
    """
    settings.storage_dir.mkdir(parents=True, exist_ok=True)
    settings.storage_dir.chmod(0o700)


@dataclass(frozen=True)
class Settings:
    api_host: str = os.getenv("JOB_APPLY_API_HOST", "127.0.0.1")
    api_port: int = int(os.getenv("JOB_APPLY_API_PORT", "8000"))
    web_origin: str = os.getenv("JOB_APPLY_WEB_ORIGIN", "http://127.0.0.1:8787")
    cookie_name: str = "job_apply_session"
    token_ttl_days: int = int(os.getenv("JOB_APPLY_TOKEN_TTL_DAYS", "7"))
    storage_dir: Path = Path(os.getenv("JOB_APPLY_STORAGE_DIR", str(APP_DIR / "data"))).expanduser()
    queue_backend: str = os.getenv("JOB_APPLY_QUEUE_BACKEND", "mysql").lower()
    redis_url: str = os.getenv("JOB_APPLY_REDIS_URL", "redis://127.0.0.1:6379/0")
    run_embedded_worker: bool = _env_bool("JOB_APPLY_RUN_EMBEDDED_WORKER", True)
    max_resume_bytes: int = int(os.getenv("JOB_APPLY_MAX_RESUME_BYTES", str(10 * 1024 * 1024)))
    resume_parse_timeout_seconds: float = float(
        os.getenv("JOB_APPLY_RESUME_PARSE_TIMEOUT_SECONDS", "8")
    )
    resume_max_pages: int = int(os.getenv("JOB_APPLY_RESUME_MAX_PAGES", "50"))
    resume_max_text_chars: int = int(
        os.getenv("JOB_APPLY_RESUME_MAX_TEXT_CHARS", "2000000")
    )

    @property
    def jwt_secret(self) -> str:
        return _load_or_create_secret()

    @property
    def database_url(self) -> URL | str:
        if override := os.getenv("JOB_APPLY_DATABASE_URL"):
            return override
        db = load_config().database
        return URL.create(
            "mysql+mysqlconnector",
            username=os.getenv("JOB_APPLY_DB_USER", str(db.get("user", "root"))),
            password=os.getenv("JOB_APPLY_DB_PASSWORD", str(db.get("password", ""))),
            host=os.getenv("JOB_APPLY_DB_HOST", str(db.get("host", "127.0.0.1"))),
            port=int(os.getenv("JOB_APPLY_DB_PORT", str(db.get("port", 3306)))),
            database=os.getenv("JOB_APPLY_DB_NAME", str(db.get("name", "job_apply_mcp"))),
            query={"charset": "utf8mb4"},
        )


settings = Settings()

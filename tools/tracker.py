"""MySQL-backed application tracker.

The tracker stores every real application attempt (successful or failed),
including the exact apply link and the job metadata available at apply time.
Dry-run previews are intentionally not persisted.
"""

from __future__ import annotations

import hashlib
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import mysql.connector
from mysql.connector.connection import MySQLConnection
from sqlalchemy.engine import make_url

from config import load_config


_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS applications (
    id                  BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    job_title           VARCHAR(512) NOT NULL,
    company             VARCHAR(512) NOT NULL,
    platform            VARCHAR(64) NOT NULL,
    apply_url           TEXT NOT NULL,
    apply_url_hash      CHAR(64) CHARACTER SET ascii NOT NULL,
    job_location        VARCHAR(512),
    salary              VARCHAR(255),
    description         MEDIUMTEXT,
    posted_days_ago     INT,
    status              VARCHAR(32) NOT NULL DEFAULT 'applied',
    applied_at          DATETIME(6) NOT NULL,
    confirmation        TEXT,
    cover_note          TEXT,
    match_score         DECIMAL(5, 3),
    created_at          TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at          TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
                        ON UPDATE CURRENT_TIMESTAMP(6),
    PRIMARY KEY (id),
    UNIQUE KEY uq_applications_apply_url_hash (apply_url_hash),
    KEY idx_applications_applied_at (applied_at),
    KEY idx_applications_company_status_date (company(191), status, applied_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_CREATE_JOBS_TABLE = """
CREATE TABLE IF NOT EXISTS jobs (
    id                  BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    platform            VARCHAR(64) NOT NULL,
    title               VARCHAR(512) NOT NULL,
    company             VARCHAR(512) NOT NULL,
    location            VARCHAR(512),
    salary              VARCHAR(255),
    description         MEDIUMTEXT,
    source_url          TEXT NOT NULL,
    external_apply_url  TEXT,
    url_hash            CHAR(64) CHARACTER SET ascii NOT NULL,
    apply_mode          VARCHAR(32) NOT NULL DEFAULT 'unknown',
    match_score         DECIMAL(5, 3),
    experience_min      DECIMAL(5, 2),
    experience_max      DECIMAL(5, 2),
    posted_days_ago     INT,
    search_keyword      VARCHAR(255),
    search_location     VARCHAR(255),
    review_status       VARCHAR(32) NOT NULL DEFAULT 'new',
    notes               TEXT,
    first_seen_at       DATETIME(6) NOT NULL,
    last_seen_at        DATETIME(6) NOT NULL,
    created_at          TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at          TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
                        ON UPDATE CURRENT_TIMESTAMP(6),
    PRIMARY KEY (id),
    UNIQUE KEY uq_jobs_url_hash (url_hash),
    KEY idx_jobs_status_score (review_status, match_score),
    KEY idx_jobs_platform (platform),
    KEY idx_jobs_company (company(191)),
    KEY idx_jobs_last_seen (last_seen_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_ALLOWED_REVIEW_STATUSES = {
    "new",
    "saved",
    "queued",
    "manual_required",
    "applied",
    "manual_applied",
    "dismissed",
    "expired",
    "failed",
}
_SUCCESS_STATUSES = {"applied", "submitted", "confirmed", "manual_applied"}


def _env_or_config(
    env_name: str, database: dict[str, Any], key: str, default: Any = ""
) -> Any:
    value = os.getenv(env_name)
    return value if value is not None else database.get(key, default)


def _mysql_settings() -> dict[str, Any]:
    database = load_config().database
    database_url = os.getenv("JOB_APPLY_DATABASE_URL")
    parsed_url = make_url(database_url) if database_url else None
    if parsed_url is not None and parsed_url.get_backend_name() not in {
        "mysql",
        "mariadb",
    }:
        raise RuntimeError(
            "The legacy job tracker requires a MySQL JOB_APPLY_DATABASE_URL."
        )

    raw_name = (
        parsed_url.database
        if parsed_url is not None
        else _env_or_config("JOB_APPLY_DB_NAME", database, "name", "")
    )
    raw_user = (
        parsed_url.username
        if parsed_url is not None
        else _env_or_config("JOB_APPLY_DB_USER", database, "user", "")
    )
    name = str(raw_name or "").strip()
    user = str(raw_user or "").strip()
    if not name or not user:
        raise RuntimeError(
            "MySQL is not configured. Set database.name and database.user in "
            "~/.job-apply-mcp/config.json (or JOB_APPLY_DB_NAME/JOB_APPLY_DB_USER)."
        )

    url_query = dict(parsed_url.query) if parsed_url is not None else {}
    raw_ssl_disabled = os.getenv(
        "JOB_APPLY_DB_SSL_DISABLED",
        str(
            url_query.get(
                "ssl_disabled",
                database.get("ssl_disabled", False),
            )
        ),
    )
    ssl_disabled = (
        raw_ssl_disabled.strip().lower() in {"1", "true", "yes", "on"}
        if isinstance(raw_ssl_disabled, str)
        else bool(raw_ssl_disabled)
    )

    return {
        "host": str(
            (parsed_url.host or "127.0.0.1")
            if parsed_url is not None
            else _env_or_config("JOB_APPLY_DB_HOST", database, "host", "127.0.0.1")
        ),
        "port": int(
            parsed_url.port
            if parsed_url is not None and parsed_url.port is not None
            else _env_or_config("JOB_APPLY_DB_PORT", database, "port", 3306)
        ),
        "database": name,
        "user": user,
        "password": str(
            parsed_url.password
            if parsed_url is not None and parsed_url.password is not None
            else _env_or_config("JOB_APPLY_DB_PASSWORD", database, "password", "")
        ),
        "ssl_disabled": ssl_disabled,
        "charset": "utf8mb4",
        "collation": "utf8mb4_unicode_ci",
        "connection_timeout": 10,
        # The native _mysql_connector extension can crash when FastAPI serves
        # the initial /api/stats and /api/jobs requests concurrently on macOS
        # (mysql_server_init/mysql_real_connect race).  The pure-Python
        # connector is thread-safe for our short-lived per-request connections.
        "use_pure": True,
    }


def _connect() -> MySQLConnection:
    conn = mysql.connector.connect(**_mysql_settings())
    cursor = conn.cursor()
    try:
        cursor.execute(_CREATE_TABLE)
        cursor.execute(_CREATE_JOBS_TABLE)
        conn.commit()
    finally:
        cursor.close()
    return conn


def _url_hash(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def _normalize_job_url(url: str) -> str:
    """Remove fragments and known tracking parameters before deduplication."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return raw

    tracking_names = {
        "ref",
        "jobpos",
        "trackingid",
        "trk",
        "trkinfo",
        "originalsubdomain",
        "lipi",
        "midtoken",
        "midauthtoken",
    }
    clean_query = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        lowered = key.lower()
        if lowered.startswith("utm_") or lowered in tracking_names:
            continue
        clean_query.append((key, value))
    return urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc.lower(),
            parts.path.rstrip("/") or "/",
            urlencode(sorted(clean_query)),
            "",
        )
    )


def _job_url_hash(url: str) -> str:
    return hashlib.sha256(_normalize_job_url(url).encode("utf-8")).hexdigest()


def _utc_now() -> datetime:
    # MySQL DATETIME has no timezone field. Store naive values in UTC.
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _serialize_row(row: dict[str, Any]) -> dict[str, Any]:
    for key, value in list(row.items()):
        if isinstance(value, datetime):
            row[key] = value.isoformat(timespec="seconds") + "Z"
        elif isinstance(value, Decimal):
            row[key] = float(value)
    # Preserve the old API key while exposing the clearer database name.
    if "apply_url" in row:
        row["job_url"] = row["apply_url"]
    return row


def _optional_number(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def upsert_discovered_jobs(
    jobs: list[dict[str, Any]],
    min_score: float = 0.5,
    search_keyword: str | None = None,
    search_location: str | None = None,
) -> int:
    """Persist matching discoveries and return the number accepted for upsert.

    Existing user decisions (saved/applied/dismissed) and notes are preserved.
    Tracking-only URL parameters are ignored when deduplicating jobs.
    """
    accepted = 0
    now = _utc_now()
    conn = _connect()
    cursor = conn.cursor()
    try:
        for job in jobs:
            score = _optional_number(job.get("match_score"))
            source_url = str(job.get("apply_url") or job.get("source_url") or "").strip()
            if not source_url or score is None or score < min_score:
                continue
            external_url = str(job.get("external_apply_url") or "").strip() or None
            apply_mode = str(
                job.get("apply_mode")
                or ("external" if external_url else "auto")
            ).strip().lower()
            if apply_mode not in {"auto", "external", "unknown"}:
                apply_mode = "unknown"
            initial_status = "manual_required" if apply_mode == "external" else "new"
            keyword = job.get("search_keyword") or search_keyword
            location = job.get("search_location") or search_location

            cursor.execute(
                """
                INSERT INTO jobs
                    (platform, title, company, location, salary, description,
                     source_url, external_apply_url, url_hash, apply_mode,
                     match_score, experience_min, experience_max,
                     posted_days_ago, search_keyword, search_location,
                     review_status, first_seen_at, last_seen_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    platform=VALUES(platform),
                    title=VALUES(title),
                    company=VALUES(company),
                    location=VALUES(location),
                    salary=VALUES(salary),
                    description=VALUES(description),
                    source_url=VALUES(source_url),
                    external_apply_url=COALESCE(VALUES(external_apply_url), external_apply_url),
                    apply_mode=VALUES(apply_mode),
                    match_score=VALUES(match_score),
                    experience_min=VALUES(experience_min),
                    experience_max=VALUES(experience_max),
                    posted_days_ago=VALUES(posted_days_ago),
                    search_keyword=COALESCE(VALUES(search_keyword), search_keyword),
                    search_location=COALESCE(VALUES(search_location), search_location),
                    review_status=CASE
                        WHEN review_status IN ('saved','applied','manual_applied','dismissed')
                        THEN review_status ELSE VALUES(review_status) END,
                    last_seen_at=VALUES(last_seen_at)
                """,
                (
                    str(job.get("platform") or "unknown")[:64],
                    str(job.get("title") or "Unknown")[:512],
                    str(job.get("company") or "Unknown")[:512],
                    str(job.get("location") or "")[:512] or None,
                    str(job.get("salary") or "")[:255] or None,
                    job.get("description") or None,
                    source_url,
                    external_url,
                    _job_url_hash(source_url),
                    apply_mode,
                    score,
                    _optional_number(job.get("experience_min")),
                    _optional_number(job.get("experience_max")),
                    job.get("posted_days_ago"),
                    str(keyword)[:255] if keyword else None,
                    str(location)[:255] if location else None,
                    initial_status,
                    now,
                    now,
                ),
            )
            accepted += 1
        conn.commit()
        return accepted
    finally:
        cursor.close()
        conn.close()


def list_saved_jobs(
    status: str | None = None,
    platform: str | None = None,
    min_score: float | None = None,
    query: str | None = None,
    apply_mode: str | None = None,
    page: int = 1,
    page_size: int = 50,
    sort_by: str = "match_score",
    sort_order: str = "desc",
) -> dict[str, Any]:
    """List saved jobs with filters, sorting, and pagination metadata."""
    page = max(1, int(page))
    page_size = min(100, max(1, int(page_size)))
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("review_status = %s")
        params.append(status)
    if platform:
        clauses.append("platform = %s")
        params.append(platform)
    if min_score is not None:
        clauses.append("match_score >= %s")
        params.append(float(min_score))
    if apply_mode:
        clauses.append("apply_mode = %s")
        params.append(apply_mode)
    if query:
        clauses.append("(title LIKE %s OR company LIKE %s OR description LIKE %s)")
        like = f"%{query}%"
        params.extend((like, like, like))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sort_columns = {
        "match_score": "match_score",
        "last_seen_at": "last_seen_at",
        "first_seen_at": "first_seen_at",
        "title": "title",
        "company": "company",
    }
    order_column = sort_columns.get(sort_by, "match_score")
    direction = "ASC" if sort_order.lower() == "asc" else "DESC"

    conn = _connect()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(f"SELECT COUNT(*) AS total FROM jobs{where}", tuple(params))
        total = int(cursor.fetchone()["total"])
        cursor.execute(
            f"""
            SELECT id, platform, title, company, location, salary, description,
                   source_url, external_apply_url, apply_mode, match_score,
                   experience_min, experience_max, posted_days_ago,
                   search_keyword, search_location, review_status, notes,
                   first_seen_at, last_seen_at, created_at, updated_at
            FROM jobs{where}
            ORDER BY {order_column} {direction}, id DESC
            LIMIT %s OFFSET %s
            """,
            tuple(params + [page_size, (page - 1) * page_size]),
        )
        items = [_serialize_row(dict(row)) for row in cursor.fetchall()]
        return {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": (total + page_size - 1) // page_size,
        }
    finally:
        cursor.close()
        conn.close()


def get_saved_job(job_id: int) -> dict[str, Any] | None:
    conn = _connect()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SELECT * FROM jobs WHERE id = %s", (int(job_id),))
        row = cursor.fetchone()
        return _serialize_row(dict(row)) if row else None
    finally:
        cursor.close()
        conn.close()


def get_job_stats() -> dict[str, Any]:
    conn = _connect()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SELECT review_status, COUNT(*) AS count FROM jobs GROUP BY review_status")
        by_status = {row["review_status"]: int(row["count"]) for row in cursor.fetchall()}
        cursor.execute("SELECT platform, COUNT(*) AS count FROM jobs GROUP BY platform")
        by_platform = {row["platform"]: int(row["count"]) for row in cursor.fetchall()}
        return {
            "total": sum(by_status.values()),
            "by_status": by_status,
            "by_platform": by_platform,
            "new": by_status.get("new", 0),
            "saved": by_status.get("saved", 0),
            "manual_required": by_status.get("manual_required", 0),
            "applied": by_status.get("applied", 0) + by_status.get("manual_applied", 0),
            "failed": by_status.get("failed", 0),
        }
    finally:
        cursor.close()
        conn.close()


def update_saved_job(
    job_id: int, status: str | None = None, notes: str | None = None
) -> bool:
    updates: list[str] = []
    params: list[Any] = []
    if status is not None:
        if status not in _ALLOWED_REVIEW_STATUSES:
            raise ValueError(f"Unsupported review status: {status}")
        updates.append("review_status = %s")
        params.append(status)
    if notes is not None:
        updates.append("notes = %s")
        params.append(notes)
    if not updates:
        return False
    params.append(int(job_id))
    conn = _connect()
    cursor = conn.cursor()
    try:
        cursor.execute(f"UPDATE jobs SET {', '.join(updates)} WHERE id = %s", tuple(params))
        conn.commit()
        return cursor.rowcount > 0
    finally:
        cursor.close()
        conn.close()


def mark_job_manual_applied(job_id: int) -> bool:
    return update_saved_job(job_id, status="manual_applied")


def mark_saved_job_by_url(
    url: str,
    status: str,
    external_url: str | None = None,
    apply_mode: str | None = None,
) -> bool:
    if status not in _ALLOWED_REVIEW_STATUSES:
        raise ValueError(f"Unsupported review status: {status}")
    updates = ["review_status = %s"]
    params: list[Any] = [status]
    if external_url is not None:
        updates.append("external_apply_url = %s")
        params.append(external_url)
    if apply_mode is not None:
        if apply_mode not in {"auto", "external", "unknown"}:
            raise ValueError(f"Unsupported apply mode: {apply_mode}")
        updates.append("apply_mode = %s")
        params.append(apply_mode)
    normalized_hash = _job_url_hash(url)
    params.extend((normalized_hash, url, url))
    conn = _connect()
    cursor = conn.cursor()
    try:
        cursor.execute(
            f"""
            UPDATE jobs SET {', '.join(updates)}
            WHERE url_hash = %s OR source_url = %s OR external_apply_url = %s
            """,
            tuple(params),
        )
        conn.commit()
        return cursor.rowcount > 0
    finally:
        cursor.close()
        conn.close()


def record_application(
    job_title: str,
    company: str,
    platform: str,
    job_url: str,
    status: str = "applied",
    confirmation: str | None = None,
    cover_note: str | None = None,
    match_score: float | None = None,
    job_location: str | None = None,
    salary: str | None = None,
    description: str | None = None,
    posted_days_ago: int | None = None,
) -> int:
    """Insert or update an attempt, keyed by the complete apply URL."""
    conn = _connect()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            INSERT INTO applications
                (job_title, company, platform, apply_url, apply_url_hash,
                 job_location, salary, description, posted_days_ago,
                 status, applied_at, confirmation, cover_note, match_score)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                id=LAST_INSERT_ID(id),
                job_title=VALUES(job_title),
                company=VALUES(company),
                platform=VALUES(platform),
                apply_url=VALUES(apply_url),
                job_location=VALUES(job_location),
                salary=VALUES(salary),
                description=VALUES(description),
                posted_days_ago=VALUES(posted_days_ago),
                status=VALUES(status),
                applied_at=VALUES(applied_at),
                confirmation=VALUES(confirmation),
                cover_note=VALUES(cover_note),
                match_score=VALUES(match_score)
            """,
            (
                job_title,
                company,
                platform,
                job_url,
                _url_hash(job_url),
                job_location,
                salary,
                description,
                posted_days_ago,
                status,
                _utc_now(),
                confirmation,
                cover_note,
                match_score,
            ),
        )
        application_id = int(cursor.lastrowid)
        review_status = "applied" if status in _SUCCESS_STATUSES else "failed"
        cursor.execute(
            """
            UPDATE jobs SET review_status = %s
            WHERE url_hash = %s OR source_url = %s OR external_apply_url = %s
            """,
            (review_status, _job_url_hash(job_url), job_url, job_url),
        )
        conn.commit()
        return application_id
    finally:
        cursor.close()
        conn.close()


def is_already_applied(job_url: str) -> bool:
    """Return True only when the URL has a successful application row."""
    conn = _connect()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT 1 FROM applications WHERE apply_url_hash = %s AND status = 'applied'",
            (_url_hash(job_url),),
        )
        return cursor.fetchone() is not None
    finally:
        cursor.close()
        conn.close()


def count_recent_applications_for_company(company: str, days: int = 1) -> int:
    if not company or not company.strip():
        return 0
    conn = _connect()
    cursor = conn.cursor()
    try:
        cutoff = _utc_now() - timedelta(days=days)
        cursor.execute(
            """
            SELECT COUNT(*) FROM applications
            WHERE LOWER(TRIM(company)) = LOWER(TRIM(%s))
              AND status = 'applied'
              AND applied_at >= %s
            """,
            (company, cutoff),
        )
        row = cursor.fetchone()
        return int(row[0]) if row else 0
    finally:
        cursor.close()
        conn.close()


def update_status(job_url: str, status: str) -> None:
    conn = _connect()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "UPDATE applications SET status = %s WHERE apply_url_hash = %s",
            (status, _url_hash(job_url)),
        )
        review_status = "applied" if status in _SUCCESS_STATUSES else "failed"
        cursor.execute(
            """
            UPDATE jobs SET review_status = %s
            WHERE url_hash = %s OR source_url = %s OR external_apply_url = %s
            """,
            (review_status, _job_url_hash(job_url), job_url, job_url),
        )
        conn.commit()
    finally:
        cursor.close()
        conn.close()


def get_applications(days: int = 7) -> list[dict[str, Any]]:
    """Return real application attempts from the last *days* days."""
    conn = _connect()
    cursor = conn.cursor(dictionary=True)
    try:
        cutoff = _utc_now() - timedelta(days=days)
        cursor.execute(
            """
            SELECT id, job_title, company, platform, apply_url, job_location,
                   salary, description, posted_days_ago, status, applied_at,
                   confirmation, cover_note, match_score
            FROM applications
            WHERE applied_at >= %s
            ORDER BY applied_at DESC
            """,
            (cutoff,),
        )
        return [_serialize_row(dict(row)) for row in cursor.fetchall()]
    finally:
        cursor.close()
        conn.close()


def get_application_summary(days: int = 7) -> dict[str, Any]:
    apps = get_applications(days)
    by_platform: dict[str, dict[str, list[dict[str, Any]]]] = {}
    by_status: dict[str, int] = {}

    for app in apps:
        platform = app["platform"]
        status = app["status"]
        by_platform.setdefault(platform, {}).setdefault(status, []).append(app)
        by_status[status] = by_status.get(status, 0) + 1

    return {
        "total": len(apps),
        "days": days,
        "by_platform": by_platform,
        "by_status": by_status,
    }

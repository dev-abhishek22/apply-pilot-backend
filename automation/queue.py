"""Optional Redis / durable MySQL task-queue abstraction.

MySQL is the default for a one-user local installation.  Redis is selected
only when ``QUEUE_BACKEND=redis``; importing this module never imports Redis,
so setting the environment variable back to ``mysql`` removes the dependency
at runtime without a code change.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class TaskEnvelope:
    id: int | str
    task_type: str
    payload: dict[str, Any]
    attempts: int = 0
    max_attempts: int = 1
    status: str = "queued"
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@runtime_checkable
class TaskRepository(Protocol):
    """Persistence contract implemented by the FastAPI SQLAlchemy layer."""

    async def create_task(
        self, task_type: str, payload: dict[str, Any], max_attempts: int
    ) -> TaskEnvelope: ...

    async def claim_next_task(self) -> TaskEnvelope | None: ...

    async def claim_task(self, task_id: int | str) -> TaskEnvelope | None: ...

    async def complete_task(
        self, task_id: int | str, result: dict[str, Any]
    ) -> None: ...

    async def fail_task(
        self,
        task_id: int | str,
        error: str,
        *,
        retry: bool,
    ) -> None: ...

    async def cancel_task(self, task_id: int | str) -> bool: ...


class TaskQueue(Protocol):
    async def enqueue(
        self,
        task_type: str,
        payload: dict[str, Any],
        *,
        max_attempts: int = 1,
    ) -> TaskEnvelope: ...

    async def dequeue(self, *, timeout: float = 1.0) -> TaskEnvelope | None: ...

    async def complete(self, task: TaskEnvelope, result: dict[str, Any]) -> None: ...

    async def fail(self, task: TaskEnvelope, error: str, *, retry: bool) -> None: ...

    async def close(self) -> None: ...


class MySQLTaskQueue:
    """A small durable queue backed by ``automation_tasks`` in MySQL."""

    def __init__(self, repository: TaskRepository):
        self.repository = repository

    async def enqueue(
        self,
        task_type: str,
        payload: dict[str, Any],
        *,
        max_attempts: int = 1,
    ) -> TaskEnvelope:
        return await self.repository.create_task(task_type, payload, max_attempts)

    async def dequeue(self, *, timeout: float = 1.0) -> TaskEnvelope | None:
        # Polling/backoff belongs to TaskRunner so repository implementations
        # can use SELECT ... FOR UPDATE SKIP LOCKED atomically.
        return await self.repository.claim_next_task()

    async def complete(self, task: TaskEnvelope, result: dict[str, Any]) -> None:
        await self.repository.complete_task(task.id, result)

    async def fail(self, task: TaskEnvelope, error: str, *, retry: bool) -> None:
        await self.repository.fail_task(task.id, error, retry=retry)

    async def close(self) -> None:
        return None


class RedisTaskQueue(MySQLTaskQueue):
    """Redis notification queue with MySQL remaining the system of record."""

    def __init__(
        self,
        repository: TaskRepository,
        redis_client: Any,
        *,
        queue_name: str = "job-apply:tasks",
    ):
        super().__init__(repository)
        self.redis = redis_client
        self.queue_name = queue_name

    async def enqueue(
        self,
        task_type: str,
        payload: dict[str, Any],
        *,
        max_attempts: int = 1,
    ) -> TaskEnvelope:
        task = await super().enqueue(
            task_type, payload, max_attempts=max_attempts
        )
        await self.redis.rpush(self.queue_name, str(task.id))
        return task

    async def dequeue(self, *, timeout: float = 1.0) -> TaskEnvelope | None:
        seconds = max(1, int(timeout))
        item = await self.redis.blpop(self.queue_name, timeout=seconds)
        if not item:
            # Recover tasks committed to MySQL before a Redis restart.
            return await self.repository.claim_next_task()
        raw_id = item[1]
        if isinstance(raw_id, bytes):
            raw_id = raw_id.decode("utf-8")
        return await self.repository.claim_task(raw_id)

    async def fail(self, task: TaskEnvelope, error: str, *, retry: bool) -> None:
        await super().fail(task, error, retry=retry)
        if retry:
            await self.redis.rpush(self.queue_name, str(task.id))

    async def close(self) -> None:
        await self.redis.aclose()


async def build_task_queue(repository: TaskRepository) -> TaskQueue:
    backend = os.getenv(
        "JOB_APPLY_QUEUE_BACKEND", os.getenv("QUEUE_BACKEND", "mysql")
    ).strip().lower()
    if backend in {"mysql", "database", "db", ""}:
        return MySQLTaskQueue(repository)
    if backend != "redis":
        raise ValueError("QUEUE_BACKEND must be 'mysql' or 'redis'")
    try:
        from redis.asyncio import Redis
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise RuntimeError(
            "QUEUE_BACKEND=redis requires the optional 'redis' Python package"
        ) from exc
    url = os.getenv(
        "JOB_APPLY_REDIS_URL",
        os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0"),
    )
    client = Redis.from_url(url, decode_responses=False)
    await client.ping()
    return RedisTaskQueue(
        repository,
        client,
        queue_name=os.getenv(
            "JOB_APPLY_REDIS_QUEUE_NAME",
            os.getenv("REDIS_QUEUE_NAME", "job-apply:tasks"),
        ),
    )


def encode_payload(value: dict[str, Any]) -> str:
    """Stable serialization helper for repository implementations."""
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str)


def decode_payload(value: str | bytes | dict[str, Any] | None) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    loaded = json.loads(value)
    if not isinstance(loaded, dict):
        raise ValueError("Task payload must be a JSON object")
    return loaded

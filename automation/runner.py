"""Task handler registry and graceful background worker loop."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from automation.queue import TaskEnvelope, TaskQueue

logger = logging.getLogger(__name__)

TaskHandler = Callable[[TaskEnvelope], Awaitable[dict[str, Any]]]


class RetryableTaskError(RuntimeError):
    """A transient error which may be retried within the task's limit."""


@dataclass
class TaskRunner:
    queue: TaskQueue
    poll_interval: float = 1.0
    max_error_backoff: float = 30.0

    def __post_init__(self) -> None:
        self._handlers: dict[str, TaskHandler] = {}
        self._stop = asyncio.Event()

    def register(self, task_type: str, handler: TaskHandler) -> None:
        if not task_type or task_type in self._handlers:
            raise ValueError(f"Handler already registered or invalid: {task_type!r}")
        self._handlers[task_type] = handler

    def stop(self) -> None:
        self._stop.set()

    async def run_once(self) -> bool:
        task = await self.queue.dequeue(timeout=self.poll_interval)
        if task is None:
            return False
        handler = self._handlers.get(task.task_type)
        if handler is None:
            await self.queue.fail(
                task,
                f"No handler registered for task type {task.task_type!r}",
                retry=False,
            )
            return True
        try:
            result = await handler(task)
        except asyncio.CancelledError:
            raise
        except RetryableTaskError as exc:
            retry = task.attempts < task.max_attempts
            await self.queue.fail(task, str(exc), retry=retry)
        except Exception as exc:  # unexpected errors are recorded, not hidden
            logger.exception("Task %s (%s) failed", task.id, task.task_type)
            await self.queue.fail(task, str(exc), retry=False)
        else:
            await self.queue.complete(task, result)
        return True

    async def serve(self) -> None:
        consecutive_queue_errors = 0
        try:
            while not self._stop.is_set():
                try:
                    worked = await self.run_once()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # A temporary Redis/MySQL/network failure must not kill the
                    # only worker while the API continues reporting healthy.
                    consecutive_queue_errors += 1
                    logger.exception(
                        "Queue poll failed (consecutive failures: %d)",
                        consecutive_queue_errors,
                    )
                    base = max(0.05, self.poll_interval)
                    backoff = min(
                        max(base, self.max_error_backoff),
                        base * (2 ** min(consecutive_queue_errors - 1, 10)),
                    )
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                    except TimeoutError:
                        pass
                    continue
                consecutive_queue_errors = 0
                if not worked:
                    try:
                        await asyncio.wait_for(
                            self._stop.wait(), timeout=self.poll_interval
                        )
                    except TimeoutError:
                        pass
        finally:
            await self.queue.close()

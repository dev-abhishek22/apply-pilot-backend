from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from automation.queue import MySQLTaskQueue, TaskEnvelope
from automation.runner import RetryableTaskError, TaskRunner


class MemoryRepository:
    def __init__(self):
        self.tasks = []
        self.completed = {}
        self.failed = {}

    async def create_task(self, task_type, payload, max_attempts):
        task = TaskEnvelope(
            id=len(self.tasks) + 1,
            task_type=task_type,
            payload=payload,
            max_attempts=max_attempts,
        )
        self.tasks.append(task)
        return task

    async def claim_next_task(self):
        return self.tasks.pop(0) if self.tasks else None

    async def claim_task(self, task_id):
        for index, task in enumerate(self.tasks):
            if str(task.id) == str(task_id):
                return self.tasks.pop(index)
        return None

    async def complete_task(self, task_id, result):
        self.completed[task_id] = result

    async def fail_task(self, task_id, error, *, retry):
        self.failed[task_id] = {"error": error, "retry": retry}

    async def cancel_task(self, task_id):
        return False


class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_runner_completes_registered_task(self):
        repository = MemoryRepository()
        queue = MySQLTaskQueue(repository)
        runner = TaskRunner(queue)

        async def handler(task):
            return {"value": task.payload["value"] * 2}

        runner.register("double", handler)
        task = await queue.enqueue("double", {"value": 3})
        self.assertTrue(await runner.run_once())
        self.assertEqual(repository.completed[task.id], {"value": 6})

    async def test_unknown_task_is_recorded_failed(self):
        repository = MemoryRepository()
        queue = MySQLTaskQueue(repository)
        runner = TaskRunner(queue)
        task = await queue.enqueue("missing", {})
        await runner.run_once()
        self.assertFalse(repository.failed[task.id]["retry"])

    async def test_serve_recovers_after_transient_dequeue_failure(self):
        repository = MemoryRepository()
        inner = MySQLTaskQueue(repository)

        class FlakyQueue:
            def __init__(self):
                self.failures = 1
                self.closed = False

            async def dequeue(self, *, timeout=1.0):
                if self.failures:
                    self.failures -= 1
                    raise ConnectionError("temporary queue outage")
                return await inner.dequeue(timeout=timeout)

            async def complete(self, task, result):
                await inner.complete(task, result)

            async def fail(self, task, error, *, retry):
                await inner.fail(task, error, retry=retry)

            async def close(self):
                self.closed = True

        queue = FlakyQueue()
        runner = TaskRunner(queue, poll_interval=0.01, max_error_backoff=0.02)

        async def handler(task):
            runner.stop()
            return {"ok": True}

        runner.register("work", handler)
        task = await inner.enqueue("work", {})
        await asyncio.wait_for(runner.serve(), timeout=1)

        self.assertEqual(repository.completed[task.id], {"ok": True})
        self.assertTrue(queue.closed)

    async def test_standalone_runner_registers_connection_handler(self):
        from automation.worker import build_runner

        repository = MemoryRepository()
        queue = MySQLTaskQueue(repository)
        with patch(
            "automation.worker.build_task_queue",
            new=AsyncMock(return_value=queue),
        ):
            runner = await build_runner()

        self.assertIn("connect_platform", runner._handlers)


if __name__ == "__main__":
    unittest.main()

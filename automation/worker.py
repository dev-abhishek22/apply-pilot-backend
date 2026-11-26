"""Worker bootstrap for embedded FastAPI use or ``python -m automation.worker``."""

from __future__ import annotations

import asyncio
import logging

from automation.handlers import application_handler, search_handler
from automation.queue import TaskEnvelope, build_task_queue
from automation.runner import TaskRunner
from automation.sqlalchemy_repository import (
    SQLAlchemyApplicationPersistence,
    SQLAlchemySearchPersistence,
    SQLAlchemyTaskRepository,
)
from local_api.connection_tasks import connect_platform_handler

logger = logging.getLogger(__name__)


async def build_runner(*, poll_interval: float = 1.0) -> TaskRunner:
    repository = SQLAlchemyTaskRepository()
    queue = await build_task_queue(repository)
    runner = TaskRunner(queue=queue, poll_interval=poll_interval)

    async def handle_search(task: TaskEnvelope):
        user_id = int(task.payload.get("user_id") or 0)
        if user_id <= 0:
            raise ValueError("search_jobs task requires user_id")
        return await search_handler(SQLAlchemySearchPersistence(user_id))(task)

    async def handle_application(task: TaskEnvelope):
        user_id = int(task.payload.get("user_id") or 0)
        if user_id <= 0:
            raise ValueError("apply_batch task requires user_id")
        return await application_handler(SQLAlchemyApplicationPersistence(user_id))(task)

    runner.register("search_jobs", handle_search)
    runner.register("apply_batch", handle_application)
    runner.register("connect_platform", connect_platform_handler)
    return runner


async def serve() -> None:
    runner = await build_runner()
    logger.info("Automation worker started")
    await runner.serve()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass

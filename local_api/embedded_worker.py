from __future__ import annotations

from automation.worker import build_runner


async def build_local_runner():
    return await build_runner()

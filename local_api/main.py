from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import ipaddress
import logging

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from tools.tracker import _connect as ensure_legacy_schema
from .database import Base, engine
from .recovery import reconcile_interrupted_work
from .routers import auth, companies, connections, profile, resumes, workflow
from .settings import ensure_runtime_dirs, settings


logger = logging.getLogger(__name__)


def is_loopback_client(host: str | None) -> bool:
    if host in {"localhost", "testclient"}:
        return True
    if not host:
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if address.is_loopback:
        return True
    mapped = getattr(address, "ipv4_mapped", None)
    return bool(mapped and mapped.is_loopback)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_runtime_dirs()
    # The production/local database is MySQL and retains the existing tracker
    # tables. SQLite overrides are useful for isolated smoke tests and should
    # not unexpectedly connect to the configured MySQL instance.
    if engine.dialect.name == "mysql":
        legacy = ensure_legacy_schema()
        legacy.close()
    Base.metadata.create_all(engine)
    recovered = reconcile_interrupted_work()
    if any(recovered.values()):
        logger.warning("Recovered interrupted local work: %s", recovered)
    runner = None
    worker_task = None
    if settings.run_embedded_worker:
        from .embedded_worker import build_local_runner

        runner = await build_local_runner()
        worker_task = asyncio.create_task(runner.serve(), name="job-apply-worker")
    try:
        yield
    finally:
        if runner is not None and worker_task is not None:
            runner.stop()
            try:
                await asyncio.wait_for(worker_task, timeout=5)
            except TimeoutError:
                worker_task.cancel()
                await asyncio.gather(worker_task, return_exceptions=True)


app = FastAPI(title="Job Apply Local API", version="1.0.0", lifespan=lifespan)


@app.middleware("http")
async def local_clients_only(request: Request, call_next):
    """Keep the personal API private even if uvicorn is bound too broadly."""
    client_host = request.client.host if request.client else None
    if not is_loopback_client(client_host):
        return JSONResponse(
            status_code=403,
            content={"detail": "This personal API accepts local clients only"},
        )
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        settings.web_origin,
        "http://localhost:8787",
        "http://127.0.0.1:8787",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(auth.router)
app.include_router(profile.router)
app.include_router(resumes.router)
app.include_router(connections.router)
app.include_router(companies.router)
app.include_router(workflow.router)


@app.get("/health")
def health():
    return {"status": "ok", "mode": "local", "queue_backend": settings.queue_backend}


def run() -> None:
    import uvicorn
    host = settings.api_host.strip().lower()
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise RuntimeError(
            "JOB_APPLY_API_HOST must be localhost or a loopback IP; "
            "this personal API must not be exposed to the network."
        )
    uvicorn.run("local_api.main:app", host=settings.api_host, port=settings.api_port, reload=False)


if __name__ == "__main__":
    run()

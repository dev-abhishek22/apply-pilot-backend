# Python Backend

The backend is a local-only FastAPI application with MySQL persistence,
Alembic migrations, Playwright browser automation and a durable task worker.
It serves the Next.js dashboard but can also run as an MCP server or terminal
application.

## Requirements

- Python 3.12 (the repository includes a `.python-version` file)
- MySQL running locally
- Firefox installed through Playwright for automation

Create the backend's self-contained environment from this repository:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m playwright install firefox
```

## Run

```bash
python start_backend.py
```

The launcher reads the local `.env` when present, runs `alembic upgrade head`,
then starts FastAPI at `http://127.0.0.1:8000`. Check it with:

```bash
curl http://127.0.0.1:8000/health
```

Use `python start_backend.py --skip-migrate` only when you intentionally do not
want to run migrations.

## Configuration

The default personal configuration is stored privately in
`~/.job-apply-mcp/config.json`. Environment variables override it. Copy only
the settings you need from `.env.example` into a local `.env`; do not commit
passwords or API secrets.

Important values:

- `JOB_APPLY_WEB_ORIGIN=http://127.0.0.1:8787`
- `JOB_APPLY_QUEUE_BACKEND=mysql` keeps Redis disabled.
- `JOB_APPLY_QUEUE_BACKEND=redis` and `JOB_APPLY_REDIS_URL=...` enable Redis.
- `JOB_APPLY_RUN_EMBEDDED_WORKER=true` runs the worker inside FastAPI.
- `JOB_APPLY_HEADLESS=true` runs supported search/apply flows headlessly after
  the required platform login has been saved.

MySQL remains the system of record even when Redis is selected as the queue.
Uploads, browser state and local secrets are stored under
`~/.job-apply-mcp/`.

## Other entry points

```bash
python server.py                 # MCP stdio server
python run.py                    # legacy terminal runner
python -m automation.worker      # standalone worker
python dashboard.py              # legacy dashboard on port 8788
```

Run the standalone worker only after setting
`JOB_APPLY_RUN_EMBEDDED_WORKER=false` for the API, otherwise two workers may
consume the same queue.

## Database and tests

```bash
python -m alembic upgrade head
python -m alembic current
python -m unittest discover -s tests -t . -q
```

All commands above should be run from the `backend/` directory so top-level
imports and the Alembic configuration resolve correctly.

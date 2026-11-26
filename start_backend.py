#!/usr/bin/env python3
"""Apply database migrations and start the local Python backend."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def _load_dotenv(path: Path) -> None:
    """Load the small local .env format without adding a dotenv dependency."""
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(
            key.strip(), value.strip().strip('"').strip("'")
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--skip-migrate",
        action="store_true",
        help="Start without running the Alembic migration first.",
    )
    args = parser.parse_args()

    _load_dotenv(ROOT / ".env")
    if not args.skip_migrate:
        migration = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=ROOT,
            env=os.environ.copy(),
            check=False,
        )
        if migration.returncode != 0:
            print(
                "Database migration failed; the backend was not started.",
                file=sys.stderr,
            )
            return migration.returncode

    from local_api.main import run

    run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

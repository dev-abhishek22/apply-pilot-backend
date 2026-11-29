#!/usr/bin/env python3
"""Import a company CSV into one local ApplyPilot account."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from start_backend import _load_dotenv  # noqa: E402


_load_dotenv(ROOT / ".env")

from sqlalchemy import func, select  # noqa: E402

from local_api.database import SessionLocal  # noqa: E402
from local_api.models import User  # noqa: E402
from local_api.routers.companies import (  # noqa: E402
    import_company_names,
    parse_company_csv,
)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_file", type=Path, help="UTF-8 company CSV")
    parser.add_argument(
        "--email",
        help="Account email. Optional only when exactly one active account exists.",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    try:
        content = args.csv_file.read_bytes()
        names = parse_company_csv(content)
    except (OSError, ValueError) as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 2

    with SessionLocal.begin() as db:
        if args.email:
            user = db.scalar(
                select(User).where(
                    func.lower(User.email) == args.email.strip().casefold(),
                    User.is_active.is_(True),
                )
            )
            if user is None:
                print("Import failed: active account not found", file=sys.stderr)
                return 2
        else:
            users = db.scalars(
                select(User)
                .where(User.is_active.is_(True))
                .order_by(User.id)
                .limit(2)
            ).all()
            if len(users) != 1:
                print(
                    "Import failed: use --email when there is not exactly one active account",
                    file=sys.stderr,
                )
                return 2
            user = users[0]

        result = import_company_names(
            db,
            user.id,
            names,
            source="catalog",
        )

    print(
        "Imported {imported_count}; skipped {skipped_count}; catalog total {total}.".format(
            **result
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

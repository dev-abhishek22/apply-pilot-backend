from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def _migration_module():
    path = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "0005_search_keyword_filters.py"
    )
    spec = importlib.util.spec_from_file_location(
        "search_filter_migration_under_test", path
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load search-filter migration")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SearchFilterMigrationTests(unittest.TestCase):
    def test_existing_search_runs_receive_empty_filter_lists(self) -> None:
        engine = sa.create_engine("sqlite://")
        metadata = sa.MetaData()
        search_runs = sa.Table(
            "search_runs",
            metadata,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        )
        metadata.create_all(engine)

        with engine.begin() as connection:
            connection.execute(search_runs.insert().values(id=1))
            context = MigrationContext.configure(connection)
            migration = _migration_module()
            migration.op = Operations(context)
            migration.upgrade()

            columns = {
                column["name"]: column
                for column in sa.inspect(connection).get_columns("search_runs")
            }
            self.assertFalse(columns["preferred_keywords"]["nullable"])
            self.assertFalse(columns["excluded_keywords"]["nullable"])
            row = connection.execute(
                sa.text(
                    "SELECT preferred_keywords, excluded_keywords "
                    "FROM search_runs WHERE id = 1"
                )
            ).one()
            self.assertEqual(tuple(row), ("[]", "[]"))


if __name__ == "__main__":
    unittest.main()

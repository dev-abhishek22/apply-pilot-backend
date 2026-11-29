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
        / "0003_target_companies.py"
    )
    spec = importlib.util.spec_from_file_location(
        "target_company_migration_under_test", path
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load target-company migration")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TargetCompanyMigrationTests(unittest.TestCase):
    def test_sqlite_migrated_primary_key_auto_increments(self):
        engine = sa.create_engine("sqlite://")
        metadata = sa.MetaData()
        sa.Table(
            "app_users",
            metadata,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        )
        sa.Table(
            "search_runs",
            metadata,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        )
        metadata.create_all(engine)

        with engine.begin() as connection:
            connection.execute(sa.text("INSERT INTO app_users DEFAULT VALUES"))
            connection.execute(sa.text("INSERT INTO search_runs DEFAULT VALUES"))
            context = MigrationContext.configure(connection)
            migration = _migration_module()
            migration.op = Operations(context)
            migration.upgrade()

            id_type = connection.execute(
                sa.text(
                    "SELECT type FROM pragma_table_info('target_companies') "
                    "WHERE name = 'id'"
                )
            ).scalar_one()
            self.assertEqual(id_type.upper(), "INTEGER")

            connection.execute(
                sa.text(
                    "INSERT INTO target_companies "
                    "(user_id, name, normalized_name, source, created_at, updated_at) "
                    "VALUES (1, 'OpenAI', 'openai', 'catalog', "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                )
            )
            company_id = connection.execute(
                sa.text("SELECT id FROM target_companies")
            ).scalar_one()
            self.assertEqual(company_id, 1)
            target_snapshot = connection.execute(
                sa.text("SELECT target_companies FROM search_runs WHERE id = 1")
            ).scalar_one()
            self.assertEqual(target_snapshot, "[]")


if __name__ == "__main__":
    unittest.main()

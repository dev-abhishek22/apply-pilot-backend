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
        / "0004_application_form_answers.py"
    )
    spec = importlib.util.spec_from_file_location(
        "form_answer_migration_under_test", path
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load form-answer migration")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FormAnswerMigrationTests(unittest.TestCase):
    def test_sqlite_table_and_indexes_are_created(self) -> None:
        engine = sa.create_engine("sqlite://")
        metadata = sa.MetaData()
        users = sa.Table(
            "app_users",
            metadata,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        )
        batches = sa.Table(
            "application_batches",
            metadata,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        )
        items = sa.Table(
            "application_batch_items",
            metadata,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        )
        jobs = sa.Table(
            "job_matches",
            metadata,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        )
        metadata.create_all(engine)

        with engine.begin() as connection:
            connection.execute(users.insert().values(id=1))
            connection.execute(batches.insert().values(id=2))
            connection.execute(items.insert().values(id=3))
            connection.execute(jobs.insert().values(id=4))
            context = MigrationContext.configure(connection)
            migration = _migration_module()
            migration.op = Operations(context)
            migration.upgrade()

            inspector = sa.inspect(connection)
            self.assertIn(
                "application_form_answers", inspector.get_table_names()
            )
            self.assertEqual(
                {
                    "idx_form_answers_user_created",
                    "idx_form_answers_user_question",
                    "idx_form_answers_batch_item",
                },
                {index["name"] for index in inspector.get_indexes("application_form_answers")},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO application_form_answers "
                    "(user_id, batch_id, batch_item_id, job_match_id, platform, "
                    "question, normalized_question, answer, application_outcome, "
                    "attempt_number, sequence_number, created_at, updated_at) "
                    "VALUES (1, 2, 3, 4, 'linkedin', 'Experience?', "
                    "'experience?', '3', 'confirmed', 1, 1, "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                )
            )
            row_id = connection.execute(
                sa.text("SELECT id FROM application_form_answers")
            ).scalar_one()
            self.assertEqual(row_id, 1)


if __name__ == "__main__":
    unittest.main()

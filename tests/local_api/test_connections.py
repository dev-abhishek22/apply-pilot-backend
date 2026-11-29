from __future__ import annotations

import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from config import AppConfig
from local_api.connection_tasks import _set_connection
from local_api.database import Base
from local_api.models import AutomationTask, PlatformConnection, User
from local_api.routers.connections import (
    begin,
    cancel_connection,
    configured_account_label,
    disconnect,
    list_connections,
    verify,
)
from tools.session import SUPPORTED_PLATFORMS


class ConnectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(
            bind=self.engine,
            class_=Session,
            expire_on_commit=False,
        )
        self.db = self.sessions()
        self.user = User(
            email="owner@example.test",
            password_hash="x",
            display_name="Owner",
        )
        self.db.add(self.user)
        self.db.commit()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def test_configured_label_uses_only_safe_keys_then_profile_email(self) -> None:
        safe_config = AppConfig(
            email="fallback@example.test",
            credentials={
                "linkedin": {
                    "email": " specific@example.test ",
                    "username": "lower-priority",
                    "user_id": "123",
                    "phone": "9999999999",
                    "password": "never-return-this",
                    "cookie": "never-return-this-either",
                },
                "naukri": {"username": "candidate-name"},
                "cutshort": {"user_id": "candidate-123", "phone": "9999999999"},
                "hirist": {"phone": "8888888888"},
                "indeed": {"password": "secret-only"},
            },
        )
        with patch("local_api.routers.connections.load_config", return_value=safe_config):
            self.assertEqual(
                configured_account_label("linkedin"),
                "specific@example.test",
            )
            self.assertEqual(configured_account_label("naukri"), "candidate-name")
            self.assertEqual(configured_account_label("cutshort"), "candidate-123")
            self.assertEqual(configured_account_label("hirist"), "8888888888")
            self.assertEqual(
                configured_account_label("indeed"),
                "fallback@example.test",
            )
            self.assertEqual(
                configured_account_label("glassdoor"),
                "fallback@example.test",
            )

        secret_only = AppConfig(
            email="",
            credentials={
                "linkedin": {
                    "password": "do-not-display",
                    "cookie": "also-do-not-display",
                }
            },
        )
        with patch("local_api.routers.connections.load_config", return_value=secret_only):
            self.assertIsNone(configured_account_label("linkedin"))

        long_identifier = "x" * 300
        long_config = AppConfig(
            credentials={"linkedin": {"username": long_identifier}},
        )
        with patch("local_api.routers.connections.load_config", return_value=long_config):
            self.assertEqual(
                configured_account_label("linkedin"),
                long_identifier[:255],
            )

    def test_list_is_read_only_and_uses_effective_filesystem_state(self) -> None:
        original_updated_at = datetime(2025, 1, 2, 3, 4, 5)
        original_verified_at = datetime(2025, 1, 1, 3, 4, 5)
        connection = PlatformConnection(
            user_id=self.user.id,
            platform="linkedin",
            status="error",
            account_label="saved-session@example.test",
            capabilities={"search": True},
            last_verified_at=original_verified_at,
            updated_at=original_updated_at,
        )
        self.db.add(connection)
        self.db.commit()

        statements: list[str] = []

        def capture_statement(
            _connection,
            _cursor,
            statement: str,
            _parameters,
            _context,
            _executemany,
        ) -> None:
            statements.append(statement.lstrip().upper())

        event.listen(self.engine, "before_cursor_execute", capture_statement)
        try:
            with (
                patch(
                    "local_api.routers.connections.has_state",
                    side_effect=lambda platform: platform == "linkedin",
                ),
                patch(
                    "local_api.routers.connections.configured_account_label",
                    side_effect=lambda platform: f"{platform}@example.test",
                ),
            ):
                first = list_connections(user=self.user, db=self.db)
                second = list_connections(user=self.user, db=self.db)
                self.db.flush()
        finally:
            event.remove(self.engine, "before_cursor_execute", capture_statement)

        self.assertEqual(len(first), len(SUPPORTED_PLATFORMS))
        self.assertEqual(len(second), len(SUPPORTED_PLATFORMS))
        by_platform = {row.platform: row for row in first}
        self.assertEqual(by_platform["linkedin"].status, "error")
        self.assertEqual(
            by_platform["linkedin"].account_label,
            "saved-session@example.test",
        )
        self.assertEqual(by_platform["glassdoor"].status, "not_connected")
        self.assertEqual(
            by_platform["glassdoor"].account_label,
            "glassdoor@example.test",
        )
        self.assertEqual(
            self.db.scalar(select(func.count()).select_from(PlatformConnection)),
            1,
        )
        self.db.refresh(connection)
        self.assertEqual(connection.updated_at, original_updated_at)
        self.assertEqual(connection.last_verified_at, original_verified_at)
        self.assertFalse(
            any(
                statement.startswith(("INSERT", "UPDATE", "DELETE"))
                for statement in statements
            )
        )

    def test_connecting_status_wins_until_worker_confirms_session(self) -> None:
        connection = PlatformConnection(
            user_id=self.user.id,
            platform="linkedin",
            status="connecting",
            account_label="candidate@example.test",
        )
        self.db.add(connection)
        self.db.commit()

        # LinkedIn creates its persistent profile files before the person has
        # finished signing in. Those files must not expose Verify/Disconnect.
        with patch("local_api.routers.connections.has_state", return_value=True):
            rows = list_connections(user=self.user, db=self.db)

        linkedin = next(row for row in rows if row.platform == "linkedin")
        self.assertEqual(linkedin.status, "connecting")

        connection.status = "connected"
        self.db.commit()
        with patch("local_api.routers.connections.has_state", return_value=True):
            rows = list_connections(user=self.user, db=self.db)
        linkedin = next(row for row in rows if row.platform == "linkedin")
        self.assertEqual(linkedin.status, "connected")

    def test_explicit_writes_persist_and_preserve_account_label(self) -> None:
        with (
            patch(
                "local_api.routers.connections.configured_account_label",
                return_value="configured@example.test",
            ),
            patch("local_api.routers.connections.has_state", return_value=True),
        ):
            task = begin("naukri", user=self.user, db=self.db)
            first = self.db.scalar(
                select(PlatformConnection).where(
                    PlatformConnection.user_id == self.user.id,
                    PlatformConnection.platform == "naukri",
                )
            )
            self.assertIsNotNone(first)
            self.assertEqual(first.account_label, "configured@example.test")
            self.assertEqual(task.task_type, "connect_platform")

            first.account_label = "actual-session@example.test"
            self.db.commit()
            verified = verify("naukri", user=self.user, db=self.db)
            self.assertEqual(verified.status, "connecting")
            self.assertEqual(
                verified.account_label,
                "actual-session@example.test",
            )

            # The login worker owns the transition to connected. Once it has
            # confirmed login, a later Verify keeps the connected state.
            first.status = "connected"
            self.db.commit()
            verified = verify("naukri", user=self.user, db=self.db)
            self.assertEqual(verified.status, "connected")

        with tempfile.TemporaryDirectory() as temporary_directory:
            missing_session = Path(temporary_directory) / "missing-session.json"
            with (
                patch(
                    "local_api.routers.connections.configured_account_label",
                    return_value="different-config@example.test",
                ),
                patch(
                    "local_api.routers.connections.session_path",
                    return_value=missing_session,
                ),
            ):
                disconnected = disconnect("naukri", user=self.user, db=self.db)

        self.assertEqual(disconnected.status, "not_connected")
        self.assertIsNone(disconnected.account_label)
        self.assertEqual(
            self.db.scalar(select(func.count()).select_from(PlatformConnection)),
            1,
        )
        self.assertEqual(
            self.db.scalar(select(func.count()).select_from(AutomationTask)),
            1,
        )

    def test_begin_reuses_active_task_for_same_platform(self) -> None:
        with patch(
            "local_api.routers.connections.configured_account_label",
            return_value="owner@example.test",
        ):
            first = begin("hirist", user=self.user, db=self.db)
            repeated = begin("hirist", user=self.user, db=self.db)

            self.assertEqual(repeated.id, first.id)
            self.assertEqual(
                self.db.scalar(select(func.count()).select_from(AutomationTask)),
                1,
            )

            first.status = "running"
            self.db.commit()
            while_running = begin("hirist", user=self.user, db=self.db)
            self.assertEqual(while_running.id, first.id)

            first.status = "completed"
            self.db.commit()
            after_completion = begin("hirist", user=self.user, db=self.db)

        self.assertNotEqual(after_completion.id, first.id)
        self.assertEqual(
            self.db.scalar(select(func.count()).select_from(AutomationTask)),
            2,
        )

    def test_cancel_stops_only_matching_connection_tasks_and_allows_retry(self) -> None:
        with patch(
            "local_api.routers.connections.configured_account_label",
            return_value="owner@example.test",
        ):
            hirist_task = begin("hirist", user=self.user, db=self.db)
            naukri_task = begin("naukri", user=self.user, db=self.db)
            hirist_task.status = "running"
            self.db.commit()

            with patch(
                "local_api.routers.connections.clear_session_state"
            ) as clear_state:
                cancelled = cancel_connection(
                    "hirist",
                    user=self.user,
                    db=self.db,
                )

            self.db.refresh(hirist_task)
            self.db.refresh(naukri_task)
            self.assertEqual(cancelled.status, "not_connected")
            self.assertEqual(hirist_task.status, "cancelled")
            self.assertEqual(hirist_task.error, "Cancelled by user")
            self.assertEqual(naukri_task.status, "queued")
            clear_state.assert_called_once_with("hirist")

            retried = begin("hirist", user=self.user, db=self.db)

        self.assertNotEqual(retried.id, hirist_task.id)
        self.assertEqual(retried.status, "queued")

    def test_worker_write_persists_label_without_replacing_existing_one(self) -> None:
        with (
            patch("local_api.connection_tasks.SessionLocal", self.sessions),
            patch(
                "local_api.connection_tasks.configured_account_label",
                return_value="worker@example.test",
            ),
            patch("local_api.connection_tasks.has_state", return_value=True),
            patch(
                "local_api.connection_tasks.session_path",
                return_value=Path("/tmp/test-session.json"),
            ),
        ):
            _set_connection(self.user.id, "indeed", status="connected")

        self.db.expire_all()
        connection = self.db.scalar(
            select(PlatformConnection).where(
                PlatformConnection.user_id == self.user.id,
                PlatformConnection.platform == "indeed",
            )
        )
        self.assertIsNotNone(connection)
        self.assertEqual(connection.account_label, "worker@example.test")

        connection.account_label = "actual-worker-session@example.test"
        self.db.commit()
        with (
            patch("local_api.connection_tasks.SessionLocal", self.sessions),
            patch(
                "local_api.connection_tasks.configured_account_label",
                return_value="changed-config@example.test",
            ),
            patch("local_api.connection_tasks.has_state", return_value=False),
        ):
            _set_connection(self.user.id, "indeed", status="needs_attention")

        self.db.expire_all()
        self.assertEqual(
            self.db.scalar(
                select(PlatformConnection.account_label).where(
                    PlatformConnection.user_id == self.user.id,
                    PlatformConnection.platform == "indeed",
                )
            ),
            "actual-worker-session@example.test",
        )

    def test_worker_does_not_persist_profile_path_while_connecting(self) -> None:
        with (
            patch("local_api.connection_tasks.SessionLocal", self.sessions),
            patch("local_api.connection_tasks.has_state", return_value=True),
            patch(
                "local_api.connection_tasks.session_path",
                return_value=Path("/tmp/early-browser-profile"),
            ),
        ):
            _set_connection(self.user.id, "linkedin", status="connecting")

        self.db.expire_all()
        connection = self.db.scalar(
            select(PlatformConnection).where(
                PlatformConnection.user_id == self.user.id,
                PlatformConnection.platform == "linkedin",
            )
        )
        self.assertIsNotNone(connection)
        self.assertEqual(connection.status, "connecting")
        self.assertIsNone(connection.session_path)

    def test_verified_worker_label_replaces_stale_account(self) -> None:
        connection = PlatformConnection(
            user_id=self.user.id,
            platform="naukri",
            status="connected",
            account_label="stale@example.test",
        )
        self.db.add(connection)
        self.db.commit()
        with (
            patch("local_api.connection_tasks.SessionLocal", self.sessions),
            patch("local_api.connection_tasks.has_state", return_value=True),
            patch(
                "local_api.connection_tasks.session_path",
                return_value=Path("/tmp/test-session.json"),
            ),
        ):
            _set_connection(
                self.user.id,
                "naukri",
                status="connected",
                verified_account_label="actual@naukri.example",
            )

        self.db.expire_all()
        self.assertEqual(
            self.db.scalar(
                select(PlatformConnection.account_label).where(
                    PlatformConnection.user_id == self.user.id,
                    PlatformConnection.platform == "naukri",
                )
            ),
            "actual@naukri.example",
        )

    def test_cancelled_worker_cannot_restore_connected_status(self) -> None:
        connection = PlatformConnection(
            user_id=self.user.id,
            platform="hirist",
            status="not_connected",
        )
        task = AutomationTask(
            user_id=self.user.id,
            task_type="connect_platform",
            status="cancelled",
            payload={"user_id": self.user.id, "platform": "hirist"},
        )
        self.db.add_all([connection, task])
        self.db.commit()

        with (
            patch("local_api.connection_tasks.SessionLocal", self.sessions),
            patch("local_api.connection_tasks.has_state", return_value=True),
            patch(
                "local_api.connection_tasks.configured_account_label",
                return_value="owner@example.test",
            ),
        ):
            updated = _set_connection(
                self.user.id,
                "hirist",
                status="connected",
                task_id=task.id,
            )

        self.assertFalse(updated)
        self.db.refresh(connection)
        self.assertEqual(connection.status, "not_connected")

    def test_concurrent_verify_writes_create_one_connection_row(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            database_path = Path(temporary_directory) / "connections.sqlite3"
            engine = create_engine(
                f"sqlite:///{database_path}",
                connect_args={"check_same_thread": False, "timeout": 10},
            )
            Base.metadata.create_all(engine)
            sessions = sessionmaker(
                bind=engine,
                class_=Session,
                expire_on_commit=False,
            )
            with sessions.begin() as db:
                owner = User(
                    email="concurrent@example.test",
                    password_hash="x",
                    display_name="Concurrent Owner",
                )
                db.add(owner)
            owner_id = owner.id
            barrier = threading.Barrier(2)
            errors: list[Exception] = []

            def write_connection() -> None:
                db = sessions()
                try:
                    barrier.wait(timeout=5)
                    verify(
                        "linkedin",
                        user=SimpleNamespace(id=owner_id),
                        db=db,
                    )
                except Exception as exc:  # pragma: no cover - asserted below
                    errors.append(exc)
                finally:
                    db.close()

            with (
                patch(
                    "local_api.routers.connections.configured_account_label",
                    return_value="concurrent@example.test",
                ),
                patch("local_api.routers.connections.has_state", return_value=True),
            ):
                threads = [
                    threading.Thread(target=write_connection),
                    threading.Thread(target=write_connection),
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=10)

            self.assertFalse(any(thread.is_alive() for thread in threads))
            self.assertEqual(errors, [])
            with sessions() as db:
                self.assertEqual(
                    db.scalar(
                        select(func.count()).select_from(PlatformConnection)
                    ),
                    1,
                )
            engine.dispose()


if __name__ == "__main__":
    unittest.main()

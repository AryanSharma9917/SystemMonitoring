import sqlite3
import time

import pytest

from system_monitoring.storage import Database


def test_schema_initialization_is_repeatable_and_keeps_data(settings):
    database = Database(settings.database_path)
    database.initialize()
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO services (id, name, url) VALUES (?, ?, ?)",
            ("sample", "Sample service", "https://example.com/health"),
        )
    database.initialize()
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM services").fetchone()[0] == 1
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_incidents_require_a_service_and_only_one_open_incident(settings):
    database = Database(settings.database_path)
    database.initialize()
    with pytest.raises(sqlite3.IntegrityError), database.connect() as connection:
        connection.execute(
            "INSERT INTO incidents (id, service_id, reason) VALUES ('a', 'missing', 'Timeout')"
        )
    with database.connect() as connection:
        connection.execute("INSERT INTO services (id, name, url) VALUES ('s', 'Site', 'https://x')")
        connection.execute(
            "INSERT INTO incidents (id, service_id, reason) VALUES ('a', 's', 'Timeout')"
        )
    with pytest.raises(sqlite3.IntegrityError), database.connect() as connection:
        connection.execute(
            "INSERT INTO incidents (id, service_id, reason) VALUES ('b', 's', 'Timeout')"
        )


def test_newer_schema_is_never_downgraded(settings):
    database = Database(settings.database_path)
    database.initialize()
    with database.connect() as connection:
        connection.execute("PRAGMA user_version = 99")
    with pytest.raises(RuntimeError, match="newer"):
        database.initialize()
    with database.connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 99


def test_failed_transaction_rolls_back(settings):
    database = Database(settings.database_path)
    database.initialize()
    with pytest.raises(RuntimeError), database.connect() as connection:
        connection.execute("INSERT INTO services (id, name, url) VALUES ('s', 'Site', 'https://x')")
        raise RuntimeError("cancel operation")
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM services").fetchone()[0] == 0


def test_maintenance_is_bounded_and_preserves_active_work(settings):
    database = Database(settings.database_path)
    database.initialize()
    old = "2020-01-01T00:00:00.000Z"
    with database.connect() as connection:
        connection.execute("INSERT INTO services (id, name, url) VALUES ('s', 'Site', 'https://x')")
        connection.execute(
            "INSERT INTO incidents (id, service_id, reason) VALUES ('active', 's', 'Down')"
        )
        connection.execute(
            "INSERT INTO incidents (id, service_id, opened_at, resolved_at, resolution, reason) "
            "VALUES ('old', 's', ?, ?, 'recovered', 'Old')",
            (old, old),
        )
        for event_id, status in (
            ("pending", "pending"),
            ("delivered", "delivered"),
            ("failed", "failed"),
        ):
            connection.execute(
                """INSERT INTO notifications
                (event_id, incident_id, service_id, event_type, payload, created_at, status)
                VALUES (?, ?, 's', ?, '{}', ?, ?)""",
                (event_id, event_id, event_id, old, status),
            )
        connection.execute(
            "INSERT INTO sessions(token_hash, csrf_token, expires_at, created_at) "
            "VALUES ('expired', 'csrf', ?, ?)",
            (time.time() - 1, time.time() - 10),
        )
    result = database.maintain(
        incident_retention_days=1, notification_retention_days=1, batch_size=2
    )
    assert result["expired_sessions"] == 1
    assert result["resolved_incidents"] == 1
    assert result["terminal_notifications"] == 2
    with database.connect() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM incidents WHERE id='active'").fetchone()[0]
            == 1
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM notifications WHERE status='pending'"
            ).fetchone()[0]
            == 1
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM notifications WHERE status='delivered'"
            ).fetchone()[0]
            == 0
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM notifications WHERE status='failed'"
            ).fetchone()[0]
            == 0
        )
        assert connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    second = database.maintain(
        incident_retention_days=1, notification_retention_days=1, batch_size=2
    )
    assert second["resolved_incidents"] == 0
    assert second["terminal_notifications"] == 0

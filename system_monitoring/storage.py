"""SQLite schema and connection management for a single application instance."""

import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

SCHEMA_VERSION = 4
SCHEMA = (
    """CREATE TABLE services (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        url TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
        check_interval_seconds INTEGER NOT NULL DEFAULT 60
            CHECK (check_interval_seconds >= 10),
        timeout_seconds INTEGER NOT NULL DEFAULT 10 CHECK (timeout_seconds > 0),
        failure_threshold INTEGER NOT NULL DEFAULT 3 CHECK (failure_threshold > 0),
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    )""",
    """CREATE TABLE incidents (
        id TEXT PRIMARY KEY,
        service_id TEXT NOT NULL REFERENCES services(id) ON DELETE RESTRICT,
        opened_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        resolved_at TEXT,
        reason TEXT NOT NULL,
        CHECK (resolved_at IS NULL OR resolved_at >= opened_at)
    )""",
    """CREATE UNIQUE INDEX one_open_incident_per_service
        ON incidents(service_id) WHERE resolved_at IS NULL""",
    "CREATE INDEX incidents_service_history ON incidents(service_id, opened_at)",
)


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            # Acquire a write lock before reading the version so concurrent starts
            # cannot both attempt to create the initial schema.
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for statement in SCHEMA:
                    connection.execute(statement)
                version = 1
            if version > SCHEMA_VERSION:
                raise RuntimeError("Database schema is newer than this application supports")
            for target_version in range(version + 1, SCHEMA_VERSION + 1):
                for statement in MIGRATIONS[target_version]:
                    connection.execute(statement)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self.check()

    def check(self) -> None:
        # mode=rw avoids silently recreating a database deleted after startup.
        uri = self.path.resolve().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as connection:
            # Verify write access as well as schema visibility. Closing rolls back
            # this empty transaction without changing application data.
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise RuntimeError("Database schema is not initialized")
            connection.execute("SELECT id, revision, check_token FROM services LIMIT 1").fetchall()
            connection.execute("SELECT id FROM checks LIMIT 1").fetchall()
            connection.execute("SELECT id FROM incidents LIMIT 1").fetchall()
            connection.execute("SELECT event_id FROM notifications LIMIT 1").fetchall()
            connection.execute("SELECT username FROM administrators LIMIT 1").fetchall()

    def maintain(
        self,
        *,
        incident_retention_days: int = 365,
        notification_retention_days: int = 90,
        batch_size: int = 500,
    ) -> dict[str, int]:
        """Run one bounded, repeatable pass without touching active work."""
        now = time.time()
        incident_cutoff = (
            (datetime.now(UTC) - timedelta(days=incident_retention_days))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        notification_cutoff = (
            (datetime.now(UTC) - timedelta(days=notification_retention_days))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            sessions = connection.execute(
                """DELETE FROM sessions
                WHERE rowid IN (
                    SELECT rowid FROM sessions WHERE expires_at <= ? LIMIT ?
                )""",
                (now, batch_size),
            ).rowcount
            incidents = connection.execute(
                """DELETE FROM incidents
                WHERE rowid IN (
                    SELECT rowid FROM incidents
                    WHERE resolved_at IS NOT NULL AND resolved_at < ? LIMIT ?
                )""",
                (incident_cutoff, batch_size),
            ).rowcount
            notifications = connection.execute(
                """DELETE FROM notifications
                WHERE rowid IN (
                    SELECT rowid FROM notifications
                    WHERE status IN ('delivered', 'failed', 'cancelled')
                      AND created_at < ? LIMIT ?
                )""",
                (notification_cutoff, batch_size),
            ).rowcount
        with closing(sqlite3.connect(self.path, timeout=5)) as connection:
            checkpoint = connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        return {
            "expired_sessions": sessions,
            "resolved_incidents": incidents,
            "terminal_notifications": notifications,
            "wal_checkpointed_pages": checkpoint[1],
        }


# Each migration runs in the same transaction as its schema-version update.
MIGRATIONS = {
    3: (
        "ALTER TABLE services ADD COLUMN availability_since TEXT",
        "ALTER TABLE services ADD COLUMN availability_revision INTEGER NOT NULL DEFAULT 1",
        """CREATE TABLE administrators (
            id INTEGER PRIMARY KEY CHECK (id=1), username TEXT NOT NULL,
            password_hash TEXT NOT NULL, failed_attempts INTEGER NOT NULL DEFAULT 0,
            locked_until REAL NOT NULL DEFAULT 0
        )""",
        """CREATE TABLE sessions (
            token_hash TEXT PRIMARY KEY NOT NULL, csrf_token TEXT NOT NULL,
            expires_at REAL NOT NULL, created_at REAL NOT NULL
        )""",
        """CREATE TABLE notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
            incident_id TEXT NOT NULL, service_id TEXT NOT NULL, event_type TEXT NOT NULL,
            payload TEXT NOT NULL, created_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending','delivered','failed','cancelled')),
            attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL DEFAULT 0,
            last_error TEXT, delivered_at TEXT, lease_token TEXT,
            lease_until REAL NOT NULL DEFAULT 0, UNIQUE(incident_id, event_type)
        )""",
        "CREATE INDEX notifications_pending ON notifications(status, next_attempt_at, id)",
    ),
    2: (
        "ALTER TABLE services ADD COLUMN expected_status INTEGER NOT NULL DEFAULT 200",
        "ALTER TABLE services ADD COLUMN revision INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE services ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE services ADD COLUMN last_checked_at TEXT",
        "ALTER TABLE services ADD COLUMN last_check_timestamp REAL",
        "ALTER TABLE services ADD COLUMN last_outcome TEXT NOT NULL DEFAULT 'unknown'",
        "ALTER TABLE services ADD COLUMN last_status_code INTEGER",
        "ALTER TABLE services ADD COLUMN last_duration_seconds REAL",
        "ALTER TABLE services ADD COLUMN last_error TEXT",
        "ALTER TABLE services ADD COLUMN next_check_at REAL NOT NULL DEFAULT 0",
        "ALTER TABLE services ADD COLUMN check_token TEXT",
        "ALTER TABLE services ADD COLUMN check_lease_until REAL NOT NULL DEFAULT 0",
        "ALTER TABLE incidents ADD COLUMN resolution TEXT",
        """CREATE TABLE checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            service_id TEXT NOT NULL REFERENCES services(id) ON DELETE CASCADE,
            revision INTEGER NOT NULL,
            checked_at TEXT NOT NULL,
            outcome TEXT NOT NULL CHECK (outcome IN ('success', 'failure', 'blocked')),
            status_code INTEGER,
            duration_seconds REAL NOT NULL,
            reason TEXT
        )""",
        "CREATE INDEX checks_service_history ON checks(service_id, id DESC)",
    ),
    4: (
        "CREATE INDEX sessions_expiry ON sessions(expires_at)",
        "CREATE INDEX incidents_resolved_history ON incidents(resolved_at, opened_at)",
        "CREATE INDEX notifications_retention ON notifications(status, created_at)",
    ),
}

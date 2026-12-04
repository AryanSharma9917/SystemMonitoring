#!/usr/bin/env python3
"""Measure a controlled 30-service monitoring workload without external targets."""

import argparse
import json
import os
import platform
import resource
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fastapi.testclient import TestClient
from pydantic import SecretStr

from system_monitoring.config import Settings
from system_monitoring.main import create_app
from system_monitoring.models import ServiceConfiguration


class TargetHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        index = int(self.path.rsplit("/", 1)[-1])
        self.server.calls[index] = self.server.calls.get(index, 0) + 1
        call = self.server.calls[index]
        if index % 11 == 0:
            time.sleep(self.server.timeout_seconds + 0.5)
            return
        if index % 7 == 0 and call % 2 == 1:
            self.send_response(503)
        else:
            if index % 5 == 0:
                time.sleep(0.2)
            self.send_response(200)
        self.end_headers()
        self.wfile.write(b"benchmark response")

    def log_message(self, *args):
        pass


class WebhookHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.calls += 1
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.send_response(503 if self.server.calls == 1 else 204)
        self.end_headers()

    def log_message(self, *args):
        pass


@contextmanager
def server_context(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def percentile(values, percentage):
    if not values:
        return 0.0
    values = sorted(values)
    index = min(len(values) - 1, round((percentage / 100) * (len(values) - 1)))
    return round(values[index] * 1000, 2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--services", type=int, default=30)
    parser.add_argument("--duration", type=int, default=35)
    parser.add_argument("--interval", type=int, default=10)
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument("--output", type=Path, default=Path("/tmp/systemmonitoring-capacity.json"))
    args = parser.parse_args()
    if args.services < 1 or args.interval < 10 or args.duration < args.interval * 2:
        parser.error(
            "services must be positive; interval must be >=10; duration must cover two intervals"
        )

    dashboard_latencies = []
    maintenance_latencies = []
    maintenance_errors = []
    stop_maintenance = threading.Event()

    with server_context(TargetHandler) as target, server_context(WebhookHandler) as webhook:
        target.calls, target.timeout_seconds = {}, 1
        webhook.calls = 0
        target_origin = f"http://127.0.0.1:{target.server_port}"
        webhook_origin = f"http://127.0.0.1:{webhook.server_port}"
        webhook_url = f"http://127.0.0.1:{webhook.server_port}/events"
        with tempfile.TemporaryDirectory(prefix="system-monitoring-capacity-") as directory:
            database_path = Path(directory) / "monitoring.sqlite3"
            settings = Settings(
                _env_file=None,
                database_path=database_path,
                admin_password="capacity-benchmark-password",
                approved_origins=[target_origin, webhook_origin],
                private_origins=[target_origin, webhook_origin],
                webhook_url=SecretStr(webhook_url),
                webhook_allow_private=True,
                scheduler_enabled=True,
                check_concurrency=args.concurrency,
                history_per_service=100,
            )
            with TestClient(create_app(settings)) as client:
                login = client.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": "capacity-benchmark-password"},
                )
                login.raise_for_status()
                client.headers["X-CSRF-Token"] = login.json()["csrf_token"]
                repository = client.app.state.repository
                for index in range(1, args.services + 1):
                    repository.create(
                        ServiceConfiguration(
                            name=f"Capacity service {index:02d}",
                            url=f"{target_origin}/service/{index}",
                            check_interval_seconds=args.interval,
                            timeout_seconds=1,
                            failure_threshold=1,
                        )
                    )

                def maintain():
                    while not stop_maintenance.wait(5):
                        started = time.perf_counter()
                        try:
                            client.app.state.database.maintain(batch_size=50)
                        except Exception as error:  # pragma: no cover - benchmark report path
                            maintenance_errors.append(type(error).__name__)
                        finally:
                            maintenance_latencies.append(time.perf_counter() - started)

                maintenance_thread = threading.Thread(target=maintain, daemon=True)
                maintenance_thread.start()
                started = time.perf_counter()
                while time.perf_counter() - started < args.duration:
                    request_started = time.perf_counter()
                    response = client.get("/api/v1/services?limit=100")
                    dashboard_latencies.append(time.perf_counter() - request_started)
                    assert response.status_code == 200
                    time.sleep(1)
                stop_maintenance.set()
                maintenance_thread.join(timeout=10)
                with client.app.state.database.connect() as connection:
                    checks = connection.execute(
                        "SELECT outcome, COUNT(*) FROM checks GROUP BY outcome"
                    ).fetchall()
                    notification_rows = connection.execute(
                        "SELECT status, COUNT(*) FROM notifications GROUP BY status"
                    ).fetchall()
                    database_size = database_path.stat().st_size
                scheduler = client.app.state.monitor
                result = {
                    "environment": {
                        "platform": platform.platform(),
                        "python": platform.python_version(),
                        "cpu_count": os.cpu_count(),
                        "max_rss_mb": round(
                            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 2
                        ),
                    },
                    "workload": {
                        "services": args.services,
                        "duration_seconds": args.duration,
                        "interval_seconds": args.interval,
                        "probe_concurrency": args.concurrency,
                    },
                    "results": {
                        "checks_by_outcome": {row[0]: row[1] for row in checks},
                        "target_requests": sum(target.calls.values()),
                        "scheduler_last_tick_age_seconds": round(
                            time.time() - scheduler.last_tick, 3
                        ),
                        "dashboard_reads": len(dashboard_latencies),
                        "dashboard_p95_ms": percentile(dashboard_latencies, 95),
                        "maintenance_passes": len(maintenance_latencies),
                        "maintenance_p95_ms": percentile(maintenance_latencies, 95),
                        "maintenance_failures": len(maintenance_errors),
                        "notification_rows": {row[0]: row[1] for row in notification_rows},
                        "webhook_requests": webhook.calls,
                        "database_size_bytes": database_size,
                        "database_wal_size_bytes": database_path.with_name(
                            database_path.name + "-wal"
                        )
                        .stat()
                        .st_size
                        if database_path.with_name(database_path.name + "-wal").exists()
                        else 0,
                    },
                }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()

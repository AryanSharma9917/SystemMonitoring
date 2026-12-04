"""A bounded scheduler with persisted leases and orderly shutdown."""

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import suppress

from system_monitoring.checker import HttpChecker
from system_monitoring.repository import MissingService, Repository, ServiceConflict

logger = logging.getLogger("system_monitoring.monitor")


class Monitor:
    def __init__(
        self,
        repository: Repository,
        checker: HttpChecker,
        concurrency: int,
        maintenance: Callable[[], dict[str, int]] | None = None,
        maintenance_interval_seconds: int = 3600,
    ) -> None:
        self.repository = repository
        self.checker = checker
        self.concurrency = concurrency
        self.semaphore = asyncio.Semaphore(concurrency)
        self.tasks: set[asyncio.Task] = set()
        self.task: asyncio.Task | None = None
        self.last_tick: float | None = None
        self.started_at: float | None = None
        self.maintenance = maintenance
        self.maintenance_interval_seconds = maintenance_interval_seconds
        self.maintenance_task: asyncio.Task | None = None
        self.maintenance_last_run: float | None = None
        self.maintenance_failures = 0
        self.maintenance_last_duration_seconds = 0.0
        self._maintenance_lock = asyncio.Lock()

    def start(self) -> None:
        self.started_at = time.time()
        self.task = asyncio.create_task(self.run(), name="service-monitoring")

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.maintenance_task:
            self.maintenance_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.maintenance_task

    async def run_maintenance(self) -> None:
        if self.maintenance is None:
            return
        async with self._maintenance_lock:
            started = time.perf_counter()
            try:
                result = await asyncio.to_thread(self.maintenance)
                self.maintenance_last_run = time.time()
                logger.info("Periodic database maintenance completed", extra=result)
            except Exception:
                self.maintenance_failures += 1
                logger.exception("Periodic database maintenance failed")
            finally:
                self.maintenance_last_duration_seconds = time.perf_counter() - started

    async def check(self, service_id: str, *, force: bool = True) -> dict:
        async with self.semaphore:
            service = await asyncio.to_thread(self.repository.claim, service_id, force=force)
            result = await self.checker.probe(service)
            stored = await asyncio.to_thread(self.repository.record, service, result)
            logger.info(
                "Service check completed",
                extra={"service_id": service_id, "outcome": result.outcome},
            )
            return stored

    async def scheduled_check(self, service_id: str) -> None:
        try:
            await self.check(service_id, force=False)
        except (MissingService, ServiceConflict):
            # Paused, edited, removed or claimed since selecting due services.
            pass
        except Exception:
            logger.exception("Scheduled service check failed")

    async def run(self) -> None:
        next_maintenance = time.monotonic() + self.maintenance_interval_seconds
        while True:
            try:
                due = await asyncio.to_thread(self.repository.due, time.time())
                self.last_tick = time.time()
                available = self.concurrency - len(self.tasks)
                for service_id in due[: max(0, available)]:
                    task = asyncio.create_task(self.scheduled_check(service_id))
                    self.tasks.add(task)
                    task.add_done_callback(self.tasks.discard)
                if (
                    self.maintenance is not None
                    and time.monotonic() >= next_maintenance
                    and (self.maintenance_task is None or self.maintenance_task.done())
                ):
                    self.maintenance_task = asyncio.create_task(
                        self.run_maintenance(), name="database-maintenance"
                    )
                    next_maintenance = time.monotonic() + self.maintenance_interval_seconds
            except Exception:
                logger.exception("Unable to schedule service checks")
            await asyncio.sleep(1)

    def ready(self) -> bool:
        return bool(
            self.task
            and not self.task.done()
            and (time.time() - (self.last_tick or self.started_at or 0) < 10)
        )

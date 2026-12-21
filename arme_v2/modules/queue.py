"""SQLite WAL-backed async task queue with retries, depth metrics, and scaling alerts."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Callable

from ..config import Settings
from ..db import Database, utc_now
from ..logging_utils import get_logger

log = get_logger("arme_v2.queue")

SAFE_JOB_TYPES = (
    "link_health_scan",
    "morning_brief_refresh",
    "ambient_loop_plan",
    "shorts_compose",
    "utm_performance_refresh",
)
FORBIDDEN_JOB_TYPES = (
    "live_outreach",
    "live_checkout",
    "live_payout",
    "publish_affiliate_guide",
    "publish_storefront",
    "send_outreach",
    "postiz_live_publish",
)

HandlerFn = Callable[[dict[str, Any]], dict[str, Any]]


class QueueGuardrailError(ValueError):
    """Raised when a queued job would leave the draft/local boundary."""


class TaskQueueService:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self.handlers: dict[str, HandlerFn] = {}
        self._task: asyncio.Task[None] | None = None
        self._sema: asyncio.Semaphore | None = None

    def register(self, job_type: str, handler: HandlerFn) -> None:
        key = (job_type or "").strip()
        if not key:
            raise ValueError("job_type is required")
        self.handlers[key] = handler

    def enqueue(
        self,
        job_type: str,
        payload: dict[str, Any] | None = None,
        max_attempts: int = 3,
    ) -> dict[str, Any]:
        key = (job_type or "").strip()
        self._assert_safe(key)
        now = utc_now()
        with self.db.session() as conn:
            cur = conn.execute(
                """
                INSERT INTO task_queue
                    (job_type, payload_json, status, attempts, max_attempts, error, result_json, created_at)
                VALUES (?, ?, 'queued', 0, ?, '', '{}', ?)
                """,
                (key, json.dumps(payload or {}), max(1, int(max_attempts or 3)), now),
            )
            job_id = int(cur.lastrowid)
        return self.get_job(job_id)  # type: ignore[return-value]

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM task_queue WHERE id = ?", (int(job_id),)).fetchone()
        return self._row(row) if row else None

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM task_queue ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        return [self._row(r) for r in rows]

    def depth(self) -> int:
        with self.db.session() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM task_queue WHERE status IN ('queued', 'retry', 'running')"
            ).fetchone()
        return int(row[0] if row else 0)

    def metrics(self) -> dict[str, Any]:
        with self.db.session() as conn:
            counts = {
                status: int(
                    conn.execute("SELECT COUNT(*) FROM task_queue WHERE status = ?", (status,)).fetchone()[0]
                )
                for status in ("queued", "retry", "running", "completed", "failed")
            }
        depth = counts["queued"] + counts["retry"] + counts["running"]
        threshold = int(self.settings.queue_depth_alert_threshold)
        alerts = []
        if depth > threshold:
            alerts.append(
                f"Queue depth {depth} exceeded scaling threshold {threshold}; consider raising workers or adding capacity"
            )
        return {
            "depth": depth,
            "queued": counts["queued"],
            "retry": counts["retry"],
            "running": counts["running"],
            "completed": counts["completed"],
            "failed": counts["failed"],
            "concurrency": int(self.settings.queue_concurrency),
            "alert_threshold": threshold,
            "alerts": alerts,
        }

    def process_available(self, limit: int | None = None) -> dict[str, Any]:
        cap = int(limit if limit is not None else self.settings.queue_concurrency)
        cap = max(1, cap)
        processed = []
        for _ in range(cap):
            job = self._claim_next()
            if not job:
                break
            processed.append(self._run_claimed(job))
        return {"processed": len(processed), "jobs": processed, "metrics": self.metrics()}

    def start_background(self) -> None:
        if not self.settings.enable_scheduler or self._task is not None:
            return
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        self._task = asyncio.create_task(self._loop())

    async def stop_background(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _loop(self) -> None:
        interval = max(1, int(self.settings.queue_poll_interval_seconds))
        while True:
            try:
                await asyncio.to_thread(self.process_available)
            except Exception as exc:
                log.error("Queue worker tick failed", extra={"extra_fields": {"error": str(exc)}})
            await asyncio.sleep(interval)

    def _claim_next(self) -> dict[str, Any] | None:
        now = utc_now()
        with self.db.session() as conn:
            row = conn.execute(
                """
                SELECT * FROM task_queue
                WHERE status IN ('queued', 'retry')
                ORDER BY id ASC LIMIT 1
                """
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE task_queue SET status = 'running', started_at = ?, attempts = attempts + 1 WHERE id = ?",
                (now, int(row["id"])),
            )
            claimed = conn.execute("SELECT * FROM task_queue WHERE id = ?", (int(row["id"]),)).fetchone()
        return self._row(claimed) if claimed else None

    def _run_claimed(self, job: dict[str, Any]) -> dict[str, Any]:
        handler = self.handlers.get(job["job_type"])
        finished = utc_now()
        if handler is None:
            return self._finish(job["id"], "failed", {}, f"No handler registered for '{job['job_type']}'", finished)
        try:
            result = handler(job.get("payload") or {})
            if not isinstance(result, dict):
                result = {"result": result}
            return self._finish(job["id"], "completed", result, "", finished)
        except Exception as exc:
            error = str(exc)
            attempts = int(job.get("attempts") or 0)
            max_attempts = int(job.get("max_attempts") or 3)
            status = "failed" if attempts >= max_attempts else "retry"
            log.warning(
                "Queued job failed",
                extra={"extra_fields": {"job_id": job["id"], "status": status, "error": error}},
            )
            return self._finish(job["id"], status, {}, error, finished)

    def _finish(
        self,
        job_id: int,
        status: str,
        result: dict[str, Any],
        error: str,
        finished: str,
    ) -> dict[str, Any]:
        with self.db.session() as conn:
            conn.execute(
                """
                UPDATE task_queue
                SET status = ?, result_json = ?, error = ?, finished_at = ?
                WHERE id = ?
                """,
                (status, json.dumps(result, default=str), error, finished, int(job_id)),
            )
        return self.get_job(job_id)  # type: ignore[return-value]

    def _assert_safe(self, job_type: str) -> None:
        if job_type in FORBIDDEN_JOB_TYPES:
            raise QueueGuardrailError(
                "Queued jobs may only read, draft, and run local work. "
                f"Refusing job type '{job_type}'."
            )
        if job_type not in SAFE_JOB_TYPES and job_type not in self.handlers:
            raise QueueGuardrailError(f"Unknown or unsafe job type '{job_type}'")

    @staticmethod
    def _row(row: Any) -> dict[str, Any]:
        item = dict(row)
        try:
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
        except json.JSONDecodeError:
            item["payload"] = {}
        try:
            item["result"] = json.loads(item.pop("result_json") or "{}")
        except json.JSONDecodeError:
            item["result"] = {}
        return item

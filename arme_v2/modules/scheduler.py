"""Draft-only job scheduler.

Scheduled jobs may only read, draft, and queue Governance approvals.
They never auto-send outreach, auto-publish, or execute live payouts.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from typing import Any, Callable

from ..config import Settings
from ..db import Database, utc_now
from ..logging_utils import get_logger

log = get_logger("arme_v2.scheduler")

SAFE_JOB_TYPES = (
    "trend_radar_scan",
    "morning_brief_refresh",
    "draft_pipeline_queue",
)
FORBIDDEN_JOB_TYPES = (
    "live_outreach",
    "live_checkout",
    "live_payout",
    "publish_affiliate_guide",
    "publish_storefront",
    "send_outreach",
)


class SchedulerGuardrailError(ValueError):
    """Raised when a scheduled job would leave the draft-only boundary."""


class SchedulerService:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.handlers = handlers or {}
        self._task: asyncio.Task[None] | None = None

    def register(self, job_type: str, handler: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        self._assert_safe(job_type)
        self.handlers[job_type] = handler

    def list_jobs(self) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute("SELECT * FROM scheduled_jobs ORDER BY id ASC").fetchall()
        return [self._job_row(r) for r in rows]

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM scheduled_jobs WHERE id = ?", (int(job_id),)).fetchone()
        return self._job_row(row) if row else None

    def create_job(
        self,
        name: str,
        job_type: str,
        interval_seconds: int = 3600,
        enabled: bool = True,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._assert_safe(job_type)
        cleaned_name = (name or "").strip()
        if not cleaned_name:
            raise ValueError("name is required")
        interval = max(30, int(interval_seconds or 3600))
        now = utc_now()
        with self.db.session() as conn:
            cur = conn.execute(
                """
                INSERT INTO scheduled_jobs
                    (name, job_type, interval_seconds, enabled, payload_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cleaned_name,
                    job_type,
                    interval,
                    1 if enabled else 0,
                    json.dumps(payload or {}),
                    now,
                    now,
                ),
            )
            job_id = int(cur.lastrowid)
        return self.get_job(job_id)  # type: ignore[return-value]

    def update_job(self, job_id: int, **fields: Any) -> dict[str, Any]:
        job = self.get_job(job_id)
        if not job:
            raise KeyError(f"Scheduled job {job_id} not found")
        updates: dict[str, Any] = {}
        if fields.get("name") is not None:
            updates["name"] = str(fields["name"]).strip()
        if fields.get("job_type") is not None:
            self._assert_safe(str(fields["job_type"]))
            updates["job_type"] = str(fields["job_type"])
        if fields.get("interval_seconds") is not None:
            updates["interval_seconds"] = max(30, int(fields["interval_seconds"]))
        if fields.get("enabled") is not None:
            updates["enabled"] = 1 if fields["enabled"] else 0
        if fields.get("payload") is not None:
            updates["payload_json"] = json.dumps(fields["payload"])
        if updates:
            updates["updated_at"] = utc_now()
            sets = ", ".join(f"{k} = ?" for k in updates)
            with self.db.session() as conn:
                conn.execute(f"UPDATE scheduled_jobs SET {sets} WHERE id = ?", (*updates.values(), int(job_id)))
        return self.get_job(job_id)  # type: ignore[return-value]

    def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM scheduled_job_runs ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["result"] = json.loads(item.pop("result_json") or "{}")
            except json.JSONDecodeError:
                item["result"] = {}
            out.append(item)
        return out

    def tick(self, force: bool = False) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        runs = []
        for job in self.list_jobs():
            if not job["enabled"] and not force:
                continue
            if not force and not self._is_due(job, now):
                continue
            runs.append(self.run_job(int(job["id"])))
        return {"ran": len(runs), "runs": runs, "ticked_at": utc_now()}

    def run_job(self, job_id: int) -> dict[str, Any]:
        job = self.get_job(job_id)
        if not job:
            raise KeyError(f"Scheduled job {job_id} not found")
        started = utc_now()
        try:
            result = self.execute_job_type(job["job_type"], job.get("payload") or {})
            status = "completed"
            error = ""
        except Exception as exc:
            result = {}
            status = "failed"
            error = str(exc)
            log.warning("Scheduled job failed", extra={"extra_fields": {"job_id": job_id, "error": error}})
        finished = utc_now()
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO scheduled_job_runs
                    (job_id, job_type, status, result_json, error, started_at, finished_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (int(job_id), job["job_type"], status, json.dumps(result, default=str), error, started, finished),
            )
            conn.execute(
                "UPDATE scheduled_jobs SET last_run_at = ?, updated_at = ? WHERE id = ?",
                (finished, finished, int(job_id)),
            )
        return {
            "job_id": int(job_id),
            "job_type": job["job_type"],
            "status": status,
            "result": result,
            "error": error,
            "started_at": started,
            "finished_at": finished,
        }

    def execute_job_type(self, job_type: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        self._assert_safe(job_type)
        handler = self.handlers.get(job_type)
        if handler is None:
            raise SchedulerGuardrailError(f"No safe handler registered for '{job_type}'")
        result = handler(payload or {})
        self._assert_result_safe(result)
        return result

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
        while True:
            try:
                self.tick(force=False)
            except Exception as exc:
                log.error("Scheduler tick failed", extra={"extra_fields": {"error": str(exc)}})
            await asyncio.sleep(60)

    def _assert_safe(self, job_type: str) -> None:
        key = (job_type or "").strip()
        if key in FORBIDDEN_JOB_TYPES or key not in SAFE_JOB_TYPES:
            raise SchedulerGuardrailError(
                "Scheduled jobs may only read, draft, and queue Governance approvals. "
                f"Refusing job type '{key}'."
            )

    @staticmethod
    def _assert_result_safe(result: dict[str, Any]) -> None:
        if not isinstance(result, dict):
            return
        if result.get("posted") is True or result.get("published") is True or result.get("sent_live") is True:
            raise SchedulerGuardrailError("Scheduled job attempted a live send, publish, or payout")
        mode = str(result.get("mode") or "")
        if mode == "live" and result.get("status") not in ("approval_required", "queued"):
            raise SchedulerGuardrailError("Scheduled job produced a live side effect")

    @staticmethod
    def _is_due(job: dict[str, Any], now: datetime) -> bool:
        last = job.get("last_run_at")
        if not last:
            return True
        try:
            previous = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
        except ValueError:
            return True
        if previous.tzinfo is None:
            previous = previous.replace(tzinfo=timezone.utc)
        elapsed = (now - previous).total_seconds()
        return elapsed >= int(job.get("interval_seconds") or 3600)

    @staticmethod
    def _job_row(row: Any) -> dict[str, Any]:
        item = dict(row)
        item["enabled"] = bool(item["enabled"])
        try:
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
        except json.JSONDecodeError:
            item["payload"] = {}
        return item

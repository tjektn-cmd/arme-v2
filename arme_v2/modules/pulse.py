"""Pulse — Telemetry, pipeline run history, disk/spend watchdog, and closed-loop metrics."""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from typing import Any

from ..config import Settings
from ..db import Database, utc_now
from ..governance import GovernanceGate
from ..logging_utils import get_logger

log = get_logger("arme_v2.pulse")


class PulseService:
    def __init__(self, db: Database, settings: Settings, gate: GovernanceGate) -> None:
        self.db = db
        self.settings = settings
        self.gate = gate
        self._task: asyncio.Task[None] | None = None

    def check_guardrails(self, persist: bool = True) -> dict[str, Any]:
        usage = shutil.disk_usage(self.settings.data_dir)
        disk_percent = round((usage.used / usage.total) * 100.0, 2) if usage.total else 0.0
        disk_free_gb = round(usage.free / (1024**3), 2)
        daily_spend = round(self.gate.daily_spend_usd(), 2)
        spend_cap = round(self.settings.daily_spend_cap_usd, 2)

        alerts: list[str] = []
        if disk_percent >= self.settings.disk_max_percent:
            alerts.append(f"Disk usage {disk_percent}% reached threshold {self.settings.disk_max_percent}%")
        if daily_spend >= spend_cap:
            alerts.append(f"Daily spend USD {daily_spend:.2f} reached cap USD {spend_cap:.2f}")

        status = "degraded" if alerts else "ok"
        snapshot = {
            "status": status,
            "disk_percent": disk_percent,
            "disk_max_percent": self.settings.disk_max_percent,
            "disk_free_gb": disk_free_gb,
            "daily_spend_usd": daily_spend,
            "daily_spend_cap_usd": spend_cap,
            "alerts": alerts,
            "checked_at": utc_now(),
        }
        if persist:
            with self.db.session() as conn:
                conn.execute(
                    """
                    INSERT INTO watchdog_snapshots
                        (disk_percent, disk_free_gb, daily_spend_usd, status, alerts_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (disk_percent, disk_free_gb, daily_spend, status, json.dumps(alerts), snapshot["checked_at"]),
                )
        return snapshot

    def record_pipeline_run(self, pipeline_name: str, status: str, metrics: dict[str, Any]) -> dict[str, Any]:
        run_id = f"run_{uuid.uuid4().hex[:10]}"
        now = utc_now()
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO pipeline_runs (id, pipeline_name, status, metrics_json, started_at, finished_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, pipeline_name, status, json.dumps(metrics, default=str), now, now),
            )
        return {"id": run_id, "pipeline_name": pipeline_name, "status": status, "metrics": metrics, "finished_at": now}

    def list_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute("SELECT * FROM pipeline_runs ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
            return [
                {
                    "id": r["id"],
                    "pipeline_name": r["pipeline_name"],
                    "status": r["status"],
                    "metrics": json.loads(r["metrics_json"]),
                    "started_at": r["started_at"],
                    "finished_at": r["finished_at"],
                }
                for r in rows
            ]

    def metrics_summary(self) -> dict[str, Any]:
        with self.db.session() as conn:
            storefronts = conn.execute("SELECT COUNT(*) FROM storefronts").fetchone()[0]
            published = conn.execute("SELECT COUNT(*) FROM storefronts WHERE status = 'published'").fetchone()[0]
            products = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
            orders_total = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            orders_live = conn.execute("SELECT COUNT(*) FROM orders WHERE mode = 'live'").fetchone()[0]
            revenue_usd = conn.execute("SELECT COALESCE(SUM(amount_usd), 0.0) FROM orders").fetchone()[0]
            leads_total = conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
            outreach_total = conn.execute("SELECT COUNT(*) FROM outreach_logs").fetchone()[0]
            pending_approvals = conn.execute("SELECT COUNT(*) FROM approvals WHERE status = 'pending'").fetchone()[0]
            runs_total = conn.execute("SELECT COUNT(*) FROM pipeline_runs").fetchone()[0]
            dry_run_volume = conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0.0) FROM orders WHERE mode = 'dry_run'"
            ).fetchone()[0]
            paid_revenue = conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0.0) FROM orders WHERE status = 'paid' AND mode = 'live'"
            ).fetchone()[0]
            paid_orders = conn.execute(
                "SELECT COUNT(*) FROM orders WHERE status = 'paid' AND mode = 'live'"
            ).fetchone()[0]
            affiliate_clicks = conn.execute("SELECT COUNT(*) FROM affiliate_clicks").fetchone()[0]
            affiliate_links_configured = conn.execute(
                "SELECT COUNT(*) FROM affiliate_links WHERE is_configured = 1"
            ).fetchone()[0]
            affiliate_guides_published = conn.execute(
                "SELECT COUNT(*) FROM affiliate_guides WHERE status = 'published'"
            ).fetchone()[0]

        return {
            "storefronts_total": int(storefronts),
            "storefronts_published": int(published),
            "products_total": int(products),
            "orders_total": int(orders_total),
            "orders_live": int(orders_live),
            "orders_paid": int(paid_orders),
            "gross_order_volume_usd": round(float(revenue_usd), 2),
            "dry_run_order_volume_usd": round(float(dry_run_volume), 2),
            "paid_revenue_usd": round(float(paid_revenue), 2),
            "leads_total": int(leads_total),
            "outreach_total": int(outreach_total),
            "pending_approvals": int(pending_approvals),
            "pipeline_runs_total": int(runs_total),
            "affiliate_clicks_total": int(affiliate_clicks),
            "affiliate_links_configured": int(affiliate_links_configured),
            "affiliate_guides_published": int(affiliate_guides_published),
        }

    def start_watchdog(self) -> None:
        if not self.settings.enable_scheduler or self._task is not None:
            return
        self._task = asyncio.create_task(self._watchdog_loop())

    async def stop_watchdog(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _watchdog_loop(self) -> None:
        interval = max(10, int(self.settings.watchdog_interval_seconds))
        while True:
            try:
                snap = self.check_guardrails(persist=True)
                if snap["alerts"]:
                    log.warning("Guardrail alert triggered", extra={"extra_fields": snap})
            except Exception as exc:
                log.error("Watchdog check failed", extra={"extra_fields": {"error": str(exc)}})
            await asyncio.sleep(interval)

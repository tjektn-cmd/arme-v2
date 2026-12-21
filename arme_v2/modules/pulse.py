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
    def __init__(
        self,
        db: Database,
        settings: Settings,
        gate: GovernanceGate,
        telegram: Any = None,
        revenue: Any = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.gate = gate
        self.telegram = telegram
        self.revenue = revenue
        self.link_health = None
        self.queue = None
        self.cache = None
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
        if self.queue is not None:
            queue_metrics = self.queue.metrics()
            alerts.extend(queue_metrics.get("alerts") or [])
        if self.link_health is not None:
            latest = self.link_health.latest()
            if latest.get("broken_count"):
                alerts.append(f"{latest['broken_count']} affiliate link health issue(s)")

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
            manual_revenue = 0.0
            commission_revenue = 0.0
            try:
                manual_revenue = conn.execute(
                    "SELECT COALESCE(SUM(amount_usd), 0.0) FROM revenue_entries WHERE kind = 'manual'"
                ).fetchone()[0]
                commission_revenue = conn.execute(
                    "SELECT COALESCE(SUM(amount_usd), 0.0) FROM revenue_entries WHERE kind = 'affiliate_commission'"
                ).fetchone()[0]
            except Exception:
                manual_revenue = 0.0
                commission_revenue = 0.0

        paid = round(float(paid_revenue), 2)
        manual = round(float(manual_revenue), 2)
        commissions = round(float(commission_revenue), 2)
        ranking = {}
        if self.revenue is not None:
            ranking = {
                "links_by_earnings": self.revenue.rank_links(),
                "guides_by_earnings": self.revenue.rank_guides(),
            }

        return {
            "storefronts_total": int(storefronts),
            "storefronts_published": int(published),
            "products_total": int(products),
            "orders_total": int(orders_total),
            "orders_live": int(orders_live),
            "orders_paid": int(paid_orders),
            "gross_order_volume_usd": round(float(revenue_usd), 2),
            "dry_run_order_volume_usd": round(float(dry_run_volume), 2),
            "paid_revenue_usd": paid,
            "manual_revenue_usd": manual,
            "affiliate_commission_usd": commissions,
            "verified_revenue_usd": round(paid + manual + commissions, 2),
            "leads_total": int(leads_total),
            "outreach_total": int(outreach_total),
            "pending_approvals": int(pending_approvals),
            "pipeline_runs_total": int(runs_total),
            "affiliate_clicks_total": int(affiliate_clicks),
            "affiliate_links_configured": int(affiliate_links_configured),
            "affiliate_guides_published": int(affiliate_guides_published),
            **ranking,
            **self._module9_metrics(),
        }

    def _module9_metrics(self) -> dict[str, Any]:
        extra: dict[str, Any] = {
            "broken_affiliate_links": 0,
            "link_health_warnings": [],
            "queue_depth": 0,
            "queue_alerts": [],
            "cache_backend": "memory",
        }
        if self.link_health is not None:
            latest = self.link_health.latest()
            extra["broken_affiliate_links"] = int(latest.get("broken_count") or 0)
            extra["link_health_warnings"] = self.link_health.pulse_warnings()
        if self.queue is not None:
            q = self.queue.metrics()
            extra["queue_depth"] = int(q.get("depth") or 0)
            extra["queue_alerts"] = list(q.get("alerts") or [])
        if self.cache is not None:
            extra["cache_backend"] = self.cache.stats().get("backend") or "memory"
        return extra

    def morning_brief(self, persist: bool = True) -> dict[str, Any]:
        metrics = self.metrics_summary()
        guardrails = self.check_guardrails(persist=False)
        pending = self.gate.list_approvals(status_filter="pending", limit=20)
        with self.db.session() as conn:
            recent_clicks = [
                dict(r)
                for r in conn.execute(
                    "SELECT slug, utm_source, clicked_at FROM affiliate_clicks ORDER BY id DESC LIMIT 10"
                ).fetchall()
            ]
            new_leads = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, name, email, targeting_mode, score, created_at FROM leads WHERE status = 'new' ORDER BY id DESC LIMIT 10"
                ).fetchall()
            ]
            snapshots = [
                dict(r)
                for r in conn.execute(
                    "SELECT status, alerts_json, created_at FROM watchdog_snapshots ORDER BY id DESC LIMIT 5"
                ).fetchall()
            ]
        watchdog_alerts = list(guardrails.get("alerts") or [])
        for snap in snapshots:
            try:
                watchdog_alerts.extend(json.loads(snap.get("alerts_json") or "[]"))
            except json.JSONDecodeError:
                continue
        # Preserve order while dropping duplicates.
        seen: set[str] = set()
        unique_alerts = []
        for alert in watchdog_alerts:
            if alert not in seen:
                seen.add(alert)
                unique_alerts.append(alert)

        brief = {
            "generated_at": utc_now(),
            "pending_approvals": pending,
            "pending_approvals_count": len(pending),
            "recent_clicks": recent_clicks,
            "recent_clicks_count": len(recent_clicks),
            "new_leads": new_leads,
            "new_leads_count": len(new_leads),
            "verified_revenue_usd": metrics.get("verified_revenue_usd", metrics.get("paid_revenue_usd", 0.0)),
            "paid_revenue_usd": metrics.get("paid_revenue_usd", 0.0),
            "manual_revenue_usd": metrics.get("manual_revenue_usd", 0.0),
            "affiliate_commission_usd": metrics.get("affiliate_commission_usd", 0.0),
            "watchdog_alerts": unique_alerts,
            "guardrails": guardrails,
            "metrics": metrics,
            "link_health_warnings": metrics.get("link_health_warnings") or [],
            "queue_alerts": metrics.get("queue_alerts") or [],
            "queue_depth": metrics.get("queue_depth") or 0,
        }
        if persist:
            with self.db.session() as conn:
                conn.execute(
                    "INSERT INTO morning_briefs (payload_json, created_at) VALUES (?, ?)",
                    (json.dumps(brief, default=str), brief["generated_at"]),
                )
        return brief

    def latest_morning_brief(self) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute(
                "SELECT payload_json FROM morning_briefs ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if not row:
            return None
        return json.loads(row["payload_json"])

    def notify_morning_brief(self) -> dict[str, Any]:
        brief = self.morning_brief(persist=True)
        result = {"brief": brief, "telegram": None}
        if self.telegram is not None:
            result["telegram"] = self.telegram.notify(
                "morning_brief",
                (
                    f"ARME Morning Brief: {brief['pending_approvals_count']} pending approval(s), "
                    f"{brief['new_leads_count']} new lead(s), "
                    f"verified revenue ${brief['verified_revenue_usd']:.2f}, "
                    f"{len(brief['watchdog_alerts'])} watchdog alert(s)."
                ),
            )
        return result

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
                    if self.telegram is not None:
                        self.telegram.notify("watchdog", "ARME watchdog: " + "; ".join(snap["alerts"]))
            except Exception as exc:
                log.error("Watchdog check failed", extra={"extra_fields": {"error": str(exc)}})
            await asyncio.sleep(interval)

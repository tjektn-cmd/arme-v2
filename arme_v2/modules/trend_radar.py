"""Local Trend Radar — synthesize first-party ARME signals into Cortex insights."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from ..db import Database, utc_now
from ..logging_utils import get_logger
from .crew import CortexMemory

log = get_logger("arme_v2.trend_radar")


class TrendRadarService:
    def __init__(self, db: Database, cortex: CortexMemory | None = None) -> None:
        self.db = db
        self.cortex = cortex or CortexMemory(db)

    def scan(self) -> dict[str, Any]:
        insights = []
        insights.extend(self._lead_gap_insights())
        insights.extend(self._click_velocity_insights())
        insights.extend(self._revenue_insights())
        if not insights:
            insights.append(
                {
                    "kind": "baseline",
                    "title": "No strong local signals yet",
                    "detail": "Run Local Sweep, publish guides, and log verified revenue to surface trade and area gaps.",
                    "priority": "low",
                }
            )
        stored = []
        for insight in insights:
            entry = self.cortex.remember(
                "trend_radar",
                insight.get("kind") or "insight",
                json.dumps(insight),
                insight.get("priority") or "info",
            )
            stored.append({**insight, "cortex_id": entry["id"]})
        log.info("Trend radar scan complete", extra={"extra_fields": {"insights": len(stored)}})
        return {"scanned_at": utc_now(), "insights": stored, "count": len(stored)}

    def latest_insights(self, limit: int = 30) -> dict[str, Any]:
        entries = self.cortex.recall(role="trend_radar", limit=limit)
        insights = []
        seen: set[tuple[str, str]] = set()
        for entry in entries:
            try:
                payload = json.loads(entry["entry"])
            except json.JSONDecodeError:
                payload = {"detail": entry["entry"]}
            key = (str(payload.get("kind") or ""), str(payload.get("title") or payload.get("detail") or ""))
            if key in seen:
                continue
            seen.add(key)
            insights.append({**payload, "cortex_id": entry["id"], "created_at": entry["created_at"]})
        return {"insights": insights, "count": len(insights)}

    def _lead_gap_insights(self) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                """
                SELECT keyword, location, targeting_mode, COUNT(*) AS n,
                       SUM(CASE WHEN has_website = 0 THEN 1 ELSE 0 END) AS no_site
                FROM leads
                GROUP BY keyword, location, targeting_mode
                ORDER BY n DESC
                """
            ).fetchall()
        insights = []
        for row in rows:
            no_site = int(row["no_site"] or 0)
            total = int(row["n"] or 0)
            if total <= 0:
                continue
            trade = row["keyword"] or "local services"
            area = row["location"] or "unknown area"
            if no_site >= 1 or str(row["targeting_mode"] or "") in ("no_website", "needs_upgrade"):
                insights.append(
                    {
                        "kind": "lead_gap",
                        "title": f"{trade} gap in {area}",
                        "detail": (
                            f"{no_site} of {total} {trade} leads in {area} have no website "
                            f"(targeting {row['targeting_mode'] or 'all'}). Queue Demo Agency drafts for review."
                        ),
                        "trade": trade,
                        "area": area,
                        "lead_count": total,
                        "no_website_count": no_site,
                        "priority": "high" if no_site >= 2 else "medium",
                    }
                )
        return insights[:8]

    def _click_velocity_insights(self) -> list[dict[str, Any]]:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        with self.db.session() as conn:
            rows = conn.execute(
                """
                SELECT slug,
                       SUM(CASE WHEN clicked_at >= ? THEN 1 ELSE 0 END) AS recent,
                       COUNT(*) AS total
                FROM affiliate_clicks
                GROUP BY slug
                ORDER BY recent DESC, total DESC
                """,
                (cutoff,),
            ).fetchall()
        insights = []
        for row in rows:
            recent = int(row["recent"] or 0)
            total = int(row["total"] or 0)
            if total <= 0:
                continue
            insights.append(
                {
                    "kind": "click_velocity",
                    "title": f"/go/{row['slug']} click velocity",
                    "detail": f"{recent} click(s) in the last 7 days, {total} total. Promote the matching published guide if the link is configured.",
                    "slug": row["slug"],
                    "recent_clicks": recent,
                    "total_clicks": total,
                    "priority": "high" if recent >= 2 else "medium",
                }
            )
        return insights[:8]

    def _revenue_insights(self) -> list[dict[str, Any]]:
        insights = []
        with self.db.session() as conn:
            paid = conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0.0) FROM orders WHERE status = 'paid' AND mode = 'live'"
            ).fetchone()[0]
            commissions = conn.execute(
                """
                SELECT affiliate_slug, COALESCE(SUM(amount_usd), 0.0) AS earnings, COUNT(*) AS n
                FROM revenue_entries
                WHERE kind = 'affiliate_commission' AND affiliate_slug != ''
                GROUP BY affiliate_slug
                ORDER BY earnings DESC
                """
            ).fetchall()
            deposits = conn.execute(
                """
                SELECT lead_id, COALESCE(SUM(amount_usd), 0.0) AS earnings
                FROM revenue_entries
                WHERE kind IN ('deposit', 'service_payment') AND lead_id IS NOT NULL
                GROUP BY lead_id
                ORDER BY earnings DESC
                """
            ).fetchall()
        if float(paid or 0) > 0:
            insights.append(
                {
                    "kind": "verified_revenue",
                    "title": "Verified paid order revenue",
                    "detail": f"USD {float(paid):.2f} in webhook-verified paid orders.",
                    "amount_usd": round(float(paid), 2),
                    "priority": "medium",
                }
            )
        for row in commissions[:5]:
            insights.append(
                {
                    "kind": "commission_performance",
                    "title": f"{row['affiliate_slug']} commission performance",
                    "detail": f"USD {float(row['earnings']):.2f} across {int(row['n'])} logged commission(s).",
                    "slug": row["affiliate_slug"],
                    "amount_usd": round(float(row["earnings"]), 2),
                    "priority": "high" if float(row["earnings"]) >= 20 else "medium",
                }
            )
        for row in deposits[:5]:
            insights.append(
                {
                    "kind": "lead_deposit",
                    "title": f"Lead {row['lead_id']} deposit revenue",
                    "detail": f"USD {float(row['earnings']):.2f} verified deposit/service payments tied to this lead.",
                    "lead_id": int(row["lead_id"]),
                    "amount_usd": round(float(row["earnings"]), 2),
                    "priority": "medium",
                }
            )
        return insights

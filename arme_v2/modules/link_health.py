"""Affiliate /go/{slug} destination health and click-to-revenue conversion monitor."""

from __future__ import annotations

import os
import time
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from ..config import Settings
from ..db import Database, utc_now
from ..logging_utils import get_logger
from .affiliate import UNCONFIGURED, AffiliateService

log = get_logger("arme_v2.link_health")

CheckerFn = Callable[[str, float], dict[str, Any]]


def default_http_checker(url: str, timeout: float = 5.0) -> dict[str, Any]:
    started = time.monotonic()
    try:
        response = httpx.head(url, timeout=timeout, follow_redirects=True)
        if response.status_code in (405, 403, 400) or response.status_code >= 500:
            response = httpx.get(url, timeout=timeout, follow_redirects=True)
        latency_ms = int((time.monotonic() - started) * 1000)
        ok = 200 <= int(response.status_code) < 400
        return {
            "ok": ok,
            "status_code": int(response.status_code),
            "final_url": str(response.url),
            "error": "" if ok else "http_error",
            "latency_ms": latency_ms,
        }
    except httpx.TimeoutException:
        return {
            "ok": False,
            "status_code": 0,
            "final_url": url,
            "error": "timeout",
            "latency_ms": int(timeout * 1000),
        }
    except Exception as exc:
        return {
            "ok": False,
            "status_code": 0,
            "final_url": url,
            "error": str(exc)[:200] or "request_failed",
            "latency_ms": int((time.monotonic() - started) * 1000),
        }


class LinkHealthService:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        affiliate: AffiliateService,
        telegram: Any = None,
        http_checker: CheckerFn | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.affiliate = affiliate
        self.telegram = telegram
        self.http_checker = http_checker

    def network_allowed(self) -> bool:
        if os.getenv("PYTEST_CURRENT_TEST"):
            return False
        if os.getenv("ARME_TESTING", "").lower() in ("1", "true", "yes"):
            return False
        return True

    def scan(self, notify: bool = True) -> dict[str, Any]:
        results = []
        now = utc_now()
        timeout = float(self.settings.link_health_timeout_seconds)
        for link in self.affiliate.list_links():
            row = self._check_link(link, timeout)
            row["checked_at"] = now
            results.append(row)
            self._persist(row)
        conversion = self.conversion_health()
        broken = [r for r in results if r["status"] not in ("ok",)]
        warnings = [c for c in conversion["links"] if c.get("warning")]
        summary = {
            "checked_at": now,
            "results": results,
            "broken_count": len(broken),
            "unconfigured_count": sum(1 for r in results if r["status"] == "unconfigured"),
            "warnings": [r["slug"] + ": " + r["status"] for r in broken],
            "conversion": conversion,
            "conversion_warnings": [w["slug"] + ": " + w["warning"] for w in warnings],
        }
        if notify and (broken or warnings) and self.telegram is not None:
            bits = summary["warnings"][:8] + summary["conversion_warnings"][:4]
            self.telegram.notify("link_health", "ARME link health: " + "; ".join(bits) if bits else "ARME link health scan")
        return summary

    def latest(self) -> dict[str, Any]:
        with self.db.session() as conn:
            rows = conn.execute(
                """
                SELECT h.* FROM link_health_checks h
                INNER JOIN (
                    SELECT slug, MAX(id) AS max_id FROM link_health_checks GROUP BY slug
                ) latest ON latest.max_id = h.id
                ORDER BY h.slug ASC
                """
            ).fetchall()
        results = [dict(r) for r in rows]
        broken = [r for r in results if r.get("status") not in ("ok", None)]
        conversion = self.conversion_health()
        return {
            "results": results,
            "broken_count": len(broken),
            "warnings": [f"{r['slug']}: {r['status']}" for r in broken],
            "conversion": conversion,
        }

    def conversion_health(self) -> dict[str, Any]:
        links = []
        with self.db.session() as conn:
            link_rows = conn.execute(
                """
                SELECT l.slug, l.label, l.click_count, l.is_configured,
                       COALESCE(SUM(r.amount_usd), 0.0) AS revenue_usd
                FROM affiliate_links l
                LEFT JOIN revenue_entries r ON r.affiliate_slug = l.slug
                GROUP BY l.id
                ORDER BY l.id ASC
                """
            ).fetchall()
            campaign_rows = conn.execute(
                """
                SELECT CASE WHEN utm_campaign = '' THEN '(none)' ELSE utm_campaign END AS utm_campaign,
                       COUNT(*) AS clicks
                FROM affiliate_clicks
                GROUP BY 1
                ORDER BY clicks DESC
                """
            ).fetchall()
        for row in link_rows:
            clicks = int(row["click_count"] or 0)
            revenue = round(float(row["revenue_usd"] or 0.0), 2)
            warning = ""
            if not row["is_configured"]:
                warning = "Link is unconfigured"
            elif clicks >= 1 and revenue <= 0:
                warning = "Clicks recorded with no verified revenue"
            links.append(
                {
                    "slug": row["slug"],
                    "label": row["label"],
                    "configured": bool(row["is_configured"]),
                    "clicks": clicks,
                    "revenue_usd": revenue,
                    "conversion_usd_per_click": round(revenue / clicks, 4) if clicks else 0.0,
                    "warning": warning,
                }
            )
        campaigns = []
        with self.db.session() as conn:
            for row in campaign_rows:
                name = row["utm_campaign"]
                revenue = 0.0
                try:
                    if name != "(none)":
                        revenue = float(
                            conn.execute(
                                "SELECT COALESCE(SUM(amount_usd), 0.0) FROM revenue_entries WHERE utm_campaign = ?",
                                (name,),
                            ).fetchone()[0]
                        )
                except Exception:
                    revenue = 0.0
                clicks = int(row["clicks"])
                warning = "Clicks recorded with no verified revenue" if clicks and revenue <= 0 else ""
                campaigns.append(
                    {
                        "utm_campaign": name,
                        "clicks": clicks,
                        "revenue_usd": round(revenue, 2),
                        "warning": warning,
                    }
                )
        return {"links": links, "campaigns": campaigns}

    def pulse_warnings(self) -> list[str]:
        latest = self.latest()
        warnings = list(latest.get("warnings") or [])
        for row in latest.get("conversion", {}).get("links") or []:
            if row.get("warning"):
                warnings.append(f"{row['slug']}: {row['warning']}")
        # de-dupe, preserve order
        seen: set[str] = set()
        out = []
        for item in warnings:
            if item not in seen:
                seen.add(item)
                out.append(item)
        return out

    def _check_link(self, link: dict[str, Any], timeout: float) -> dict[str, Any]:
        slug = link["slug"]
        dest = str(link.get("destination_url") or "")
        base = {
            "slug": slug,
            "destination_url": dest,
            "http_status": 0,
            "final_url": "",
            "latency_ms": 0,
            "error": "",
        }
        if not link.get("is_configured") or dest.strip().lower() == UNCONFIGURED:
            return {**base, "status": "unconfigured", "error": "unconfigured"}
        parts = urlsplit(dest)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return {**base, "status": "invalid_destination", "error": "invalid_destination"}

        checker = self.http_checker
        if checker is None:
            if not self.network_allowed():
                return {
                    **base,
                    "status": "skipped_test_mode",
                    "error": "network_disabled_in_test_mode",
                }
            checker = default_http_checker
        result = checker(dest, timeout)
        error = str(result.get("error") or "")
        status_code = int(result.get("status_code") or 0)
        if error == "timeout":
            status = "timeout"
        elif not result.get("ok"):
            status = "http_error" if status_code else (error or "broken")
        else:
            status = "ok"
        return {
            **base,
            "status": status,
            "http_status": status_code,
            "final_url": str(result.get("final_url") or dest),
            "latency_ms": int(result.get("latency_ms") or 0),
            "error": error,
        }

    def _persist(self, row: dict[str, Any]) -> None:
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO link_health_checks
                    (slug, destination_url, status, http_status, final_url, latency_ms, error, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["slug"],
                    row.get("destination_url") or "",
                    row["status"],
                    int(row.get("http_status") or 0),
                    row.get("final_url") or "",
                    int(row.get("latency_ms") or 0),
                    row.get("error") or "",
                    row.get("checked_at") or utc_now(),
                ),
            )

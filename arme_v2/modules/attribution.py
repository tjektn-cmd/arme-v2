"""Closed-loop UTM attribution + deterministic 14-day kill-or-scale scoring.

Public funnel events (written by main.py, never allowed to break a public route):
- offer_view  GET /offer/highlevel
- click       GET /go/{slug}   (affiliate redirect)
- lead_claim  POST /offer/highlevel/claim (valid claims only)

Admin (Bearer token):
- POST /api/attribution/link         build a UTM-tagged URL
- POST /api/attribution/conversions  record a verified revenue conversion
- GET  /api/attribution/summary      leaderboard grouped by (source, campaign, content)

UTM values are untrusted input: lower-cased, trimmed, restricted to a safe character
set and capped at 80 characters before they are stored or rendered.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..db import Database, utc_now
from ..logging_utils import get_logger

log = get_logger("arme_v2.attribution")

UTM_KEYS: tuple[str, ...] = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
EVENT_TYPES: tuple[str, ...] = ("click", "offer_view", "lead_claim", "conversion")
MAX_UTM_LEN = 80
DIRECT = "direct"
DEFAULT_BASE_URL = "http://18.217.138.45:8000"

SCALE_MIN_CLAIMS = 2
SCALE_MIN_CLICKS = 5
KILL_MIN_AGE_DAYS = 14.0
KILL_MIN_CLICKS = 25
KILL_MIN_VIEWS = 50

_UNSAFE_RE = re.compile(r"[^a-z0-9._:+@/-]+")
_PATH_RE = re.compile(r"^/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*$")


class AttributionError(ValueError):
    """Invalid attribution input (maps to HTTP 422)."""


def sanitize_utm(value: Any) -> str:
    """Lower-case, trim, drop unsafe characters, cap length. Non-text -> ''."""
    if value is None or isinstance(value, (dict, list, bool)):
        return ""
    text = str(value).strip().lower()
    text = re.sub(r"\s+", "-", text)
    text = _UNSAFE_RE.sub("", text)
    text = text.strip("-._")
    return text[:MAX_UTM_LEN]


def extract_utm(params: Mapping[str, Any] | None) -> dict[str, str]:
    """Return sanitized UTM values present in a mapping (query params or body)."""
    out: dict[str, str] = {}
    if not params:
        return out
    for key in UTM_KEYS:
        try:
            raw = params.get(key)
        except Exception:
            raw = None
        val = sanitize_utm(raw)
        if val:
            out[key] = val
    return out


def _parse_ts(value: str) -> datetime:
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _pct(num: int, den: int) -> float:
    return round(100.0 * num / den, 2) if den else 0.0


def verdict_for(
    *,
    offer_views: int,
    clicks: int,
    lead_claims: int,
    conversions: int,
    age_days: float,
) -> tuple[str, str]:
    """Deterministic 14-day kill-or-scale rule. Returns (verdict, reason)."""
    if conversions > 0:
        return "scale", f"{conversions} verified conversion(s) recorded."
    if lead_claims >= SCALE_MIN_CLAIMS and clicks >= SCALE_MIN_CLICKS:
        return "scale", f"{lead_claims} lead claims and {clicks} clicks with no conversion logged yet."
    if (
        age_days >= KILL_MIN_AGE_DAYS
        and (clicks >= KILL_MIN_CLICKS or offer_views >= KILL_MIN_VIEWS)
        and lead_claims == 0
        and conversions == 0
    ):
        return "kill", (
            f"{age_days:.1f} days old with {offer_views} offer views and {clicks} clicks, "
            "but zero lead claims and zero conversions."
        )
    if age_days < KILL_MIN_AGE_DAYS:
        return "keep_testing", f"Only {age_days:.1f} of {KILL_MIN_AGE_DAYS:.0f} days elapsed; not enough signal to kill."
    if lead_claims > 0:
        return "keep_testing", (
            f"{lead_claims} lead claim(s) but below the scale bar "
            f"(>= {SCALE_MIN_CLAIMS} claims and >= {SCALE_MIN_CLICKS} clicks)."
        )
    return "keep_testing", (
        f"No leads yet, but traffic is below the kill bar "
        f"(>= {KILL_MIN_CLICKS} clicks or >= {KILL_MIN_VIEWS} offer views)."
    )


class AttributionService:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------ writes
    def record(
        self,
        event_type: str,
        *,
        target_path: str = "",
        slug: str = "",
        utm: Mapping[str, str] | None = None,
        revenue_usd: float = 0.0,
        referrer: str = "",
        notes: str = "",
    ) -> int:
        if event_type not in EVENT_TYPES:
            raise AttributionError(f"event_type must be one of {', '.join(EVENT_TYPES)}")
        u = dict(utm or {})
        with self.db.session() as conn:
            cur = conn.execute(
                """
                INSERT INTO utm_events
                    (event_type, target_path, slug, utm_source, utm_medium, utm_campaign,
                     utm_content, utm_term, revenue_usd, referrer, notes, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_type,
                    str(target_path or "")[:300],
                    sanitize_utm(slug)[:80],
                    u.get("utm_source") or DIRECT,
                    u.get("utm_medium", ""),
                    u.get("utm_campaign", ""),
                    u.get("utm_content", ""),
                    u.get("utm_term", ""),
                    round(float(revenue_usd or 0.0), 2),
                    str(referrer or "")[:500],
                    str(notes or "")[:2000],
                    utc_now(),
                ),
            )
            return int(cur.lastrowid or 0)

    def record_safe(self, event_type: str, **kwargs: Any) -> None:
        """Best-effort tracking for public routes: never raises."""
        try:
            self.record(event_type, **kwargs)
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("UTM event not recorded: %s", type(exc).__name__)

    def record_conversion(self, data: Mapping[str, Any]) -> dict[str, Any]:
        slug = sanitize_utm(data.get("slug") or "")
        if not slug:
            raise AttributionError("slug is required")
        try:
            revenue = float(data.get("revenue_usd") or 0.0)
        except (TypeError, ValueError):
            raise AttributionError("revenue_usd must be a number")
        if not math.isfinite(revenue) or revenue < 0 or revenue > 1_000_000:
            raise AttributionError("revenue_usd must be between 0 and 1,000,000")
        utm = extract_utm(data)
        notes = data.get("notes") or ""
        if isinstance(notes, (dict, list)):
            raise AttributionError("notes must be text")
        notes = "".join(ch for ch in str(notes) if ch in "\n\t" or ord(ch) >= 32)
        event_id = self.record(
            "conversion",
            target_path=f"/go/{slug}",
            slug=slug,
            utm=utm,
            revenue_usd=revenue,
            notes=notes,
        )
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM utm_events WHERE id = ?", (event_id,)).fetchone()
        return dict(row)

    # ------------------------------------------------------------ reads
    def count(self) -> int:
        with self.db.session() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM utm_events").fetchone()[0])

    def summary(self, days: int = 14) -> dict[str, Any]:
        days = max(1, min(int(days), 365))
        now = datetime.now(timezone.utc)
        since = (now - timedelta(days=days)).isoformat()
        with self.db.session() as conn:
            rows = conn.execute(
                """
                SELECT utm_source, utm_campaign, utm_content,
                       SUM(CASE WHEN event_type = 'offer_view' THEN 1 ELSE 0 END) AS offer_views,
                       SUM(CASE WHEN event_type = 'click' THEN 1 ELSE 0 END) AS clicks,
                       SUM(CASE WHEN event_type = 'lead_claim' THEN 1 ELSE 0 END) AS lead_claims,
                       SUM(CASE WHEN event_type = 'conversion' THEN 1 ELSE 0 END) AS conversions,
                       SUM(CASE WHEN event_type = 'conversion' THEN revenue_usd ELSE 0 END) AS revenue_usd,
                       MIN(created_at) AS first_seen_at,
                       MAX(created_at) AS last_seen_at
                FROM utm_events
                WHERE created_at >= ?
                GROUP BY utm_source, utm_campaign, utm_content
                """,
                (since,),
            ).fetchall()
            # Age is measured from the group's first event ever, so a long-running campaign
            # does not look "new" just because the reporting window starts later.
            firsts = {
                (r["utm_source"], r["utm_campaign"], r["utm_content"]): r["first_ever"]
                for r in conn.execute(
                    """
                    SELECT utm_source, utm_campaign, utm_content, MIN(created_at) AS first_ever
                    FROM utm_events GROUP BY utm_source, utm_campaign, utm_content
                    """
                ).fetchall()
            }
        groups: list[dict[str, Any]] = []
        for r in rows:
            key = (r["utm_source"], r["utm_campaign"], r["utm_content"])
            first = firsts.get(key) or r["first_seen_at"]
            age_days = max(0.0, (now - _parse_ts(first)).total_seconds() / 86400.0)
            views, clicks = int(r["offer_views"] or 0), int(r["clicks"] or 0)
            claims, conv = int(r["lead_claims"] or 0), int(r["conversions"] or 0)
            verdict, reason = verdict_for(
                offer_views=views, clicks=clicks, lead_claims=claims, conversions=conv, age_days=age_days
            )
            groups.append(
                {
                    "utm_source": r["utm_source"],
                    "utm_campaign": r["utm_campaign"],
                    "utm_content": r["utm_content"],
                    "offer_views": views,
                    "clicks": clicks,
                    "lead_claims": claims,
                    "conversions": conv,
                    "revenue_usd": round(float(r["revenue_usd"] or 0.0), 2),
                    "click_through_rate_pct": _pct(clicks, views),
                    "claim_rate_pct": _pct(claims, views if views else clicks),
                    "first_seen_at": first,
                    "last_seen_at": r["last_seen_at"],
                    "age_days": round(age_days, 2),
                    "verdict": verdict,
                    "verdict_reason": reason,
                }
            )
        order = {"scale": 0, "keep_testing": 1, "kill": 2}
        groups.sort(
            key=lambda g: (order[g["verdict"]], -g["revenue_usd"], -g["conversions"], -g["lead_claims"], -g["clicks"])
        )
        totals = {
            "offer_views": sum(g["offer_views"] for g in groups),
            "clicks": sum(g["clicks"] for g in groups),
            "lead_claims": sum(g["lead_claims"] for g in groups),
            "conversions": sum(g["conversions"] for g in groups),
            "revenue_usd": round(sum(g["revenue_usd"] for g in groups), 2),
        }
        return {
            "days": days,
            "since": since,
            "generated_at": now.isoformat(),
            "rules": {
                "scale": "conversions > 0 OR (lead_claims >= 2 AND clicks >= 5)",
                "kill": "age_days >= 14 AND (clicks >= 25 OR offer_views >= 50) AND lead_claims == 0 AND conversions == 0",
                "keep_testing": "everything else",
            },
            "group_count": len(groups),
            "totals": totals,
            "scale_count": sum(1 for g in groups if g["verdict"] == "scale"),
            "kill_count": sum(1 for g in groups if g["verdict"] == "kill"),
            "keep_testing_count": sum(1 for g in groups if g["verdict"] == "keep_testing"),
            "groups": groups,
        }

    def overview_fields(self) -> dict[str, Any]:
        s = self.summary(days=14)
        return {
            "utm_events_count": self.count(),
            "attribution_highlights": {
                "window_days": 14,
                "scale_count": s["scale_count"],
                "kill_count": s["kill_count"],
                "keep_testing_count": s["keep_testing_count"],
                "total_revenue_usd": s["totals"]["revenue_usd"],
            },
        }


def build_tracked_url(
    *,
    base_url: str | None,
    path: str,
    utm: Mapping[str, Any] | None = None,
    default_base: str = DEFAULT_BASE_URL,
) -> dict[str, Any]:
    """Build a clean absolute URL for an ARME path with sanitized UTM params."""
    path = str(path or "").strip()
    if not path:
        raise AttributionError("path is required")
    if "://" in path or path.lower().startswith(("javascript:", "data:", "mailto:")):
        raise AttributionError("path must be a relative ARME path such as /offer/highlevel")
    if not path.startswith("/"):
        path = "/" + path
    parts = urlsplit(path)
    if parts.scheme or parts.netloc or path.startswith("//") or not _PATH_RE.match(parts.path):
        raise AttributionError("path must be a relative ARME path such as /offer/highlevel")
    base = str(base_url or "").strip() or default_base
    bp = urlsplit(base)
    if bp.scheme not in ("http", "https") or not bp.netloc:
        raise AttributionError("base_url must be an absolute http(s) URL")
    clean = extract_utm(utm)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False) if k not in UTM_KEYS]
    query += [(k, clean[k]) for k in UTM_KEYS if k in clean]
    base_path = bp.path.rstrip("/")
    url = urlunsplit((bp.scheme, bp.netloc, base_path + parts.path, urlencode(query), ""))
    return {"url": url, "path": parts.path, "base_url": f"{bp.scheme}://{bp.netloc}{base_path}", "utm": clean}


"""Affiliate Marketing Module — SMB & trades software niche.

- Program catalog + tracked short links (/go/{slug}) with click logging
- Click analytics summary
- Published comparison/buying guides (/guides/{slug}) written by the Crew (crew.py)

Safety rules:
- Starter programs are seeded as *draft* templates. Every starter link is stored as
  destination_url='unconfigured' with is_configured=0 until Thomas pastes his own
  affiliate URL. No referral IDs are ever invented.
- /go/{slug} only redirects (302) to a configured http(s) destination; anything else
  is rejected with 400 (unconfigured / unsafe) or 404 (unknown slug).
- Guides are only served publicly when status == 'published', which requires a
  Red Team pass and human approval in the Governance Gate.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from ..db import Database, utc_now
from ..logging_utils import get_logger

log = get_logger("arme_v2.affiliate")

UNCONFIGURED = "unconfigured"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}$")

# Verified on each vendor's official affiliate/partner page (HTTP 200) on 2026-12-19.
# See docs/affiliate-programs-smb-trades.md for sources and notes.
STARTER_PROGRAMS: list[dict[str, str]] = [
    {
        "name": "Jobber",
        "slug": "jobber",
        "category": "Field-service management",
        "target_trade": "HVAC, plumbing, landscaping, cleaning & home-service pros",
        "signup_url": "https://www.getjobber.com/affiliates/",
        "commission_summary": (
            "Partner Program Terms: referral fee of 20% of subscription fees collected for the "
            "first 12 months; 90-day tracking cookie (unless the Program Dashboard sets different terms)."
        ),
    },
    {
        "name": "Housecall Pro",
        "slug": "housecall-pro",
        "category": "Field-service management",
        "target_trade": "HVAC, plumbing, electrical, garage, landscaping, general contractors, automotive",
        "signup_url": "https://www.housecallpro.com/paid-affiliates/",
        "commission_summary": (
            "Earn up to $250 per customer based on industry; paid per qualified lead and more on enrollment "
            "(via PartnerStack). US & Canada leads only."
        ),
    },
    {
        "name": "FreshBooks",
        "slug": "freshbooks",
        "category": "Invoicing & accounting",
        "target_trade": "Service-based small businesses, contractors, freelancers",
        "signup_url": "https://www.freshbooks.com/affiliate-program",
        "commission_summary": (
            "Earn up to $200 per sale; paid for trial sign-ups and upgrades to a paid plan (via PartnerStack). "
            "Requires original content; not for coupon/ad-only publishers."
        ),
    },
    {
        "name": "QuickBooks Online (Intuit Product Referrals)",
        "slug": "quickbooks",
        "category": "Accounting",
        "target_trade": "Small businesses & trades needing bookkeeping",
        "signup_url": "https://quickbooks.intuit.com/partners/qbbusinessaffiliates/",
        "commission_summary": (
            "One-time payout of $25 to $300 per eligible subscription depending on plan; referral counts after "
            "the customer stays active 60 days. Requires US EIN, US address and US bank account."
        ),
    },
    {
        "name": "Square",
        "slug": "square",
        "category": "POS, payments & appointments",
        "target_trade": "Barbershops, salons, auto shops, retail & service businesses",
        "signup_url": "https://squareup.com/us/en/affiliate",
        "commission_summary": (
            "Commission on activations and select sales across eligible Square products (via Impact network); "
            "exact rate shown after partner signup. 30-day cookie; $50 minimum payout."
        ),
    },
    {
        "name": "HubSpot",
        "slug": "hubspot",
        "category": "CRM & marketing",
        "target_trade": "Growing small businesses & service companies",
        "signup_url": "https://www.hubspot.com/partners/affiliates",
        "commission_summary": "30% recurring commission for up to 1 year; 180-day cookie window.",
    },
    {
        "name": "Pipedrive",
        "slug": "pipedrive",
        "category": "Sales CRM",
        "target_trade": "Contractors & small sales teams tracking quotes and jobs",
        "signup_url": "https://www.pipedrive.com/en/affiliate-partnership",
        "commission_summary": (
            "20% revenue share for the first 12 months of a new paying customer (30% at Growth tier); "
            "90-day cookie window (via PartnerStack)."
        ),
    },
    {
        "name": "HighLevel (GoHighLevel)",
        "slug": "highlevel",
        "category": "CRM, marketing automation & agency platform",
        "target_trade": "Marketing agencies serving local businesses; local service businesses",
        "signup_url": "https://www.gohighlevel.com/affiliates",
        "commission_summary": (
            "40% recurring commissions on direct referrals (5% second-tier); last-click 90-day window; "
            "customer must stay in good standing 45 days."
        ),
    },
]


class AffiliateLinkError(ValueError):
    """Raised when a tracked link cannot be followed (maps to HTTP 400)."""


def is_valid_slug(slug: str) -> bool:
    return bool(SLUG_RE.match(slug or ""))


def validate_destination_url(url: str) -> str:
    """Return a cleaned absolute http(s) URL or raise ValueError."""
    cleaned = (url or "").strip()
    if not cleaned or cleaned.lower() == UNCONFIGURED:
        raise ValueError("Destination URL is required (paste your own affiliate link)")
    if len(cleaned) > 2000 or any(ch.isspace() for ch in cleaned) or any(ord(ch) < 32 for ch in cleaned):
        raise ValueError("Destination URL contains invalid characters")
    parts = urlsplit(cleaned)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise ValueError("Destination URL must be an absolute http:// or https:// URL")
    return cleaned


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return slug[:80] or "item"


class AffiliateService:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------ programs
    def seed_starter_programs(self) -> dict[str, Any]:
        """Idempotently seed verified SMB/trades programs as drafts with unconfigured links."""
        created_programs = 0
        created_links = 0
        now = utc_now()
        with self.db.session() as conn:
            for prog in STARTER_PROGRAMS:
                row = conn.execute("SELECT id FROM affiliate_programs WHERE name = ?", (prog["name"],)).fetchone()
                if row:
                    program_id = int(row["id"])
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO affiliate_programs
                            (name, category, target_trade, signup_url, commission_summary, status, created_at)
                        VALUES (?, ?, ?, ?, ?, 'draft', ?)
                        """,
                        (
                            prog["name"],
                            prog["category"],
                            prog["target_trade"],
                            prog["signup_url"],
                            prog["commission_summary"],
                            now,
                        ),
                    )
                    program_id = int(cur.lastrowid)
                    created_programs += 1
                exists = conn.execute("SELECT id FROM affiliate_links WHERE slug = ?", (prog["slug"],)).fetchone()
                if not exists:
                    conn.execute(
                        """
                        INSERT INTO affiliate_links
                            (slug, program_id, label, destination_url, is_configured, click_count, created_at)
                        VALUES (?, ?, ?, ?, 0, 0, ?)
                        """,
                        (prog["slug"], program_id, prog["name"], UNCONFIGURED, now),
                    )
                    created_links += 1
        log.info(
            "Affiliate starter catalog seeded",
            extra={"extra_fields": {"programs": created_programs, "links": created_links}},
        )
        return {
            "created_programs": created_programs,
            "created_links": created_links,
            "programs": self.list_programs(),
            "links": self.list_links(),
        }

    def list_programs(self) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute("SELECT * FROM affiliate_programs ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def get_program(self, program_id: int) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM affiliate_programs WHERE id = ?", (program_id,)).fetchone()
            return dict(row) if row else None

    def create_program(
        self,
        name: str,
        category: str = "",
        target_trade: str = "",
        signup_url: str = "",
        commission_summary: str = "",
        status: str = "draft",
    ) -> dict[str, Any]:
        name = name.strip()
        if not name:
            raise ValueError("Program name is required")
        if status not in ("draft", "active"):
            raise ValueError("status must be 'draft' or 'active'")
        if signup_url:
            validate_destination_url(signup_url)
        with self.db.session() as conn:
            if conn.execute("SELECT id FROM affiliate_programs WHERE name = ?", (name,)).fetchone():
                raise ValueError(f"Program '{name}' already exists")
            cur = conn.execute(
                """
                INSERT INTO affiliate_programs
                    (name, category, target_trade, signup_url, commission_summary, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (name, category, target_trade, signup_url, commission_summary, status, utc_now()),
            )
            program_id = int(cur.lastrowid)
        return self.get_program(program_id)  # type: ignore[return-value]

    def update_program(self, program_id: int, **fields: Any) -> dict[str, Any]:
        allowed = {"name", "category", "target_trade", "signup_url", "commission_summary", "status"}
        updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
        if "status" in updates and updates["status"] not in ("draft", "active"):
            raise ValueError("status must be 'draft' or 'active'")
        if updates.get("signup_url"):
            validate_destination_url(updates["signup_url"])
        if not self.get_program(program_id):
            raise KeyError(f"Program {program_id} not found")
        if updates:
            sets = ", ".join(f"{k} = ?" for k in updates)
            with self.db.session() as conn:
                conn.execute(
                    f"UPDATE affiliate_programs SET {sets} WHERE id = ?",
                    (*updates.values(), program_id),
                )
        return self.get_program(program_id)  # type: ignore[return-value]

    # --------------------------------------------------------------------- links
    @staticmethod
    def _link_row(row: Any) -> dict[str, Any]:
        d = dict(row)
        d["is_configured"] = bool(d["is_configured"])
        d["go_path"] = f"/go/{d['slug']}"
        return d

    def list_links(self) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                """
                SELECT l.*, p.name AS program_name, p.category AS program_category
                FROM affiliate_links l LEFT JOIN affiliate_programs p ON p.id = l.program_id
                ORDER BY l.id ASC
                """
            ).fetchall()
            return [self._link_row(r) for r in rows]

    def get_link(self, slug: str) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute(
                """
                SELECT l.*, p.name AS program_name, p.category AS program_category
                FROM affiliate_links l LEFT JOIN affiliate_programs p ON p.id = l.program_id
                WHERE l.slug = ?
                """,
                (slug,),
            ).fetchone()
            return self._link_row(row) if row else None

    def create_link(
        self,
        slug: str,
        program_id: int | None = None,
        label: str = "",
        destination_url: str | None = None,
    ) -> dict[str, Any]:
        slug = (slug or "").strip().lower()
        if not is_valid_slug(slug):
            raise ValueError("slug must be lowercase letters, digits and hyphens (max 80 chars)")
        if program_id is not None and not self.get_program(program_id):
            raise KeyError(f"Program {program_id} not found")
        dest = UNCONFIGURED
        configured = 0
        if destination_url and destination_url.strip().lower() != UNCONFIGURED:
            dest = validate_destination_url(destination_url)
            configured = 1
        with self.db.session() as conn:
            if conn.execute("SELECT id FROM affiliate_links WHERE slug = ?", (slug,)).fetchone():
                raise ValueError(f"Link slug '{slug}' already exists")
            conn.execute(
                """
                INSERT INTO affiliate_links
                    (slug, program_id, label, destination_url, is_configured, click_count, created_at)
                VALUES (?, ?, ?, ?, ?, 0, ?)
                """,
                (slug, program_id, label or slug, dest, configured, utc_now()),
            )
        return self.get_link(slug)  # type: ignore[return-value]

    def update_link(self, slug: str, **fields: Any) -> dict[str, Any]:
        link = self.get_link(slug)
        if not link:
            raise KeyError(f"Link '{slug}' not found")
        updates: dict[str, Any] = {}
        if fields.get("label") is not None:
            updates["label"] = str(fields["label"])
        if fields.get("program_id") is not None:
            if not self.get_program(int(fields["program_id"])):
                raise KeyError(f"Program {fields['program_id']} not found")
            updates["program_id"] = int(fields["program_id"])
        if fields.get("destination_url") is not None:
            raw = str(fields["destination_url"]).strip()
            if not raw or raw.lower() == UNCONFIGURED:
                updates["destination_url"] = UNCONFIGURED
                updates["is_configured"] = 0
            else:
                updates["destination_url"] = validate_destination_url(raw)
                updates["is_configured"] = 1
        if updates:
            sets = ", ".join(f"{k} = ?" for k in updates)
            with self.db.session() as conn:
                conn.execute(f"UPDATE affiliate_links SET {sets} WHERE slug = ?", (*updates.values(), slug))
        return self.get_link(slug)  # type: ignore[return-value]

    # -------------------------------------------------------------------- clicks
    def resolve_and_log_click(
        self,
        slug: str,
        referrer: str = "",
        user_agent: str = "",
        utm_source: str = "",
        utm_campaign: str = "",
        utm_medium: str = "",
        utm_content: str = "",
    ) -> str:
        """Log a click and return the redirect destination. Raises KeyError / AffiliateLinkError."""
        if not is_valid_slug(slug):
            raise KeyError("Affiliate link not found")
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM affiliate_links WHERE slug = ?", (slug,)).fetchone()
            if not row:
                raise KeyError("Affiliate link not found")
            if not row["is_configured"] or str(row["destination_url"]).strip().lower() == UNCONFIGURED:
                raise AffiliateLinkError("This affiliate link is not configured yet")
            try:
                dest = validate_destination_url(row["destination_url"])
            except ValueError as exc:
                raise AffiliateLinkError("This affiliate link has an invalid destination") from exc
            conn.execute(
                """
                INSERT INTO affiliate_clicks
                    (link_id, slug, referrer, user_agent, utm_source, utm_campaign,
                     utm_medium, utm_content, clicked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(row["id"]),
                    slug,
                    (referrer or "")[:500],
                    (user_agent or "")[:500],
                    (utm_source or "")[:120],
                    (utm_campaign or "")[:120],
                    (utm_medium or "")[:120],
                    (utm_content or "")[:120],
                    utc_now(),
                ),
            )
            conn.execute("UPDATE affiliate_links SET click_count = click_count + 1 WHERE id = ?", (int(row["id"]),))
        return dest

    def analytics_summary(self, recent_limit: int = 20) -> dict[str, Any]:
        with self.db.session() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM affiliate_clicks").fetchone()[0])
            per_link = conn.execute(
                """
                SELECT l.slug, l.label, l.click_count, l.is_configured, p.name AS program_name,
                       MAX(c.clicked_at) AS last_clicked_at
                FROM affiliate_links l
                LEFT JOIN affiliate_programs p ON p.id = l.program_id
                LEFT JOIN affiliate_clicks c ON c.link_id = l.id
                GROUP BY l.id ORDER BY l.click_count DESC, l.id ASC
                """
            ).fetchall()
            by_source = conn.execute(
                """
                SELECT CASE WHEN utm_source = '' THEN '(direct/none)' ELSE utm_source END AS utm_source,
                       COUNT(*) AS clicks
                FROM affiliate_clicks GROUP BY 1 ORDER BY clicks DESC
                """
            ).fetchall()
            recent = conn.execute(
                "SELECT * FROM affiliate_clicks ORDER BY id DESC LIMIT ?", (recent_limit,)
            ).fetchall()
        links = []
        for r in per_link:
            d = dict(r)
            d["is_configured"] = bool(d["is_configured"])
            links.append(d)
        ranking = self.earnings_ranking()
        return {
            "total_clicks": total,
            "links": links,
            "by_utm_source": [dict(r) for r in by_source],
            "recent_clicks": [dict(r) for r in recent],
            "links_by_earnings": ranking["links"],
            "guides_by_earnings": ranking["guides"],
        }

    def earnings_ranking(self) -> dict[str, Any]:
        with self.db.session() as conn:
            try:
                link_rows = conn.execute(
                    """
                    SELECT l.slug, l.label, l.click_count,
                           COALESCE(SUM(r.amount_usd), 0.0) AS earnings_usd
                    FROM affiliate_links l
                    LEFT JOIN revenue_entries r ON r.affiliate_slug = l.slug
                    GROUP BY l.id
                    ORDER BY earnings_usd DESC, l.click_count DESC, l.id ASC
                    """
                ).fetchall()
                guide_rows = conn.execute(
                    """
                    SELECT g.slug, g.title, g.status,
                           COALESCE(SUM(r.amount_usd), 0.0) AS earnings_usd
                    FROM affiliate_guides g
                    LEFT JOIN revenue_entries r ON r.guide_slug = g.slug
                    GROUP BY g.id
                    ORDER BY earnings_usd DESC, g.id DESC
                    """
                ).fetchall()
            except Exception:
                return {"links": [], "guides": []}
        return {
            "links": [
                {
                    "slug": r["slug"],
                    "label": r["label"],
                    "click_count": int(r["click_count"]),
                    "earnings_usd": round(float(r["earnings_usd"]), 2),
                }
                for r in link_rows
            ],
            "guides": [
                {
                    "slug": r["slug"],
                    "title": r["title"],
                    "status": r["status"],
                    "earnings_usd": round(float(r["earnings_usd"]), 2),
                }
                for r in guide_rows
            ],
        }

    def list_clicks(self, limit: int = 5000) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM affiliate_clicks ORDER BY id ASC LIMIT ?",
                (max(1, min(int(limit), 20000)),),
            ).fetchall()
            return [dict(r) for r in rows]

    # -------------------------------------------------------------------- guides
    def list_guides(self, include_html: bool = False) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute("SELECT * FROM affiliate_guides ORDER BY id DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["red_team_passed"] = bool(d["red_team_passed"])
            d["preview_url"] = f"/guides/{d['slug']}" if d["status"] == "published" else None
            if not include_html:
                d.pop("html_content", None)
            out.append(d)
        return out

    def get_guide(self, slug: str) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM affiliate_guides WHERE slug = ?", (slug,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["red_team_passed"] = bool(d["red_team_passed"])
        return d

    def get_published_guide_html(self, slug: str) -> str | None:
        if not is_valid_slug(slug):
            return None
        guide = self.get_guide(slug)
        if not guide or guide["status"] != "published":
            return None
        return str(guide["html_content"])

    def status(self) -> dict[str, Any]:
        with self.db.session() as conn:
            programs = int(conn.execute("SELECT COUNT(*) FROM affiliate_programs").fetchone()[0])
            links = int(conn.execute("SELECT COUNT(*) FROM affiliate_links").fetchone()[0])
            configured = int(conn.execute("SELECT COUNT(*) FROM affiliate_links WHERE is_configured = 1").fetchone()[0])
            clicks = int(conn.execute("SELECT COUNT(*) FROM affiliate_clicks").fetchone()[0])
            guides = int(conn.execute("SELECT COUNT(*) FROM affiliate_guides").fetchone()[0])
            published = int(
                conn.execute("SELECT COUNT(*) FROM affiliate_guides WHERE status = 'published'").fetchone()[0]
            )
        return {
            "module": "affiliate",
            "healthy": True,
            "niche": "small-business & trades software",
            "programs_total": programs,
            "links_total": links,
            "links_configured": configured,
            "clicks_total": clicks,
            "guides_total": guides,
            "guides_published": published,
        }

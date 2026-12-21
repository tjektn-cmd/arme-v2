"""Manual income and affiliate commission logging with optional attribution."""

from __future__ import annotations

import csv
import io
from typing import Any

from ..db import Database, utc_now

REVENUE_KINDS = ("manual", "affiliate_commission", "deposit", "service_payment")
ATTRIBUTION_ONLY_KINDS = ("deposit", "service_payment")
REVENUE_CSV_FIELDS = (
    "kind",
    "amount_usd",
    "description",
    "affiliate_slug",
    "guide_slug",
    "utm_source",
    "occurred_at",
)


class RevenueService:
    def __init__(self, db: Database) -> None:
        self.db = db

    def log_entry(
        self,
        amount_usd: float,
        kind: str = "manual",
        description: str = "",
        affiliate_slug: str = "",
        guide_slug: str = "",
        utm_source: str = "",
        utm_campaign: str = "",
        utm_medium: str = "",
        utm_content: str = "",
        occurred_at: str = "",
        currency: str = "usd",
        lead_id: int | None = None,
        order_id: str = "",
    ) -> dict[str, Any]:
        kind_key = (kind or "manual").strip().lower()
        if kind_key not in REVENUE_KINDS:
            raise ValueError("kind must be 'manual', 'affiliate_commission', 'deposit', or 'service_payment'")
        try:
            amount = round(float(amount_usd), 2)
        except (TypeError, ValueError) as exc:
            raise ValueError("amount_usd must be a number") from exc
        if amount <= 0:
            raise ValueError("amount_usd must be greater than 0")

        slug = (affiliate_slug or "").strip().lower()
        guide = (guide_slug or "").strip().lower()
        if slug and not self._link_exists(slug):
            raise ValueError(f"Affiliate slug '{slug}' was not found")
        if guide and not self._guide_exists(guide):
            raise ValueError(f"Guide slug '{guide}' was not found")

        now = utc_now()
        occurred = (occurred_at or "").strip() or now
        lead_val = int(lead_id) if lead_id not in (None, "") else None
        order_key = (order_id or "").strip()
        if order_key:
            existing = self.get_entry_by_order_id(order_key)
            if existing:
                return existing
        with self.db.session() as conn:
            cur = conn.execute(
                """
                INSERT INTO revenue_entries
                    (kind, amount_usd, currency, description, affiliate_slug, guide_slug,
                     utm_source, utm_campaign, utm_medium, utm_content,
                     lead_id, order_id, occurred_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    kind_key,
                    amount,
                    (currency or "usd").strip().lower() or "usd",
                    (description or "").strip(),
                    slug,
                    guide,
                    (utm_source or "").strip()[:120],
                    (utm_campaign or "").strip()[:120],
                    (utm_medium or "").strip()[:120],
                    (utm_content or "").strip()[:120],
                    lead_val,
                    order_key,
                    occurred,
                    now,
                ),
            )
            entry_id = int(cur.lastrowid)
        return self.get_entry(entry_id)  # type: ignore[return-value]

    def get_entry_by_order_id(self, order_id: str) -> dict[str, Any] | None:
        key = (order_id or "").strip()
        if not key:
            return None
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM revenue_entries WHERE order_id = ?", (key,)).fetchone()
            return dict(row) if row else None

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM revenue_entries WHERE id = ?", (int(entry_id),)).fetchone()
            return dict(row) if row else None

    def list_entries(self, limit: int = 200) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM revenue_entries ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 5000)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def import_csv(self, csv_text: str) -> dict[str, Any]:
        text = (csv_text or "").strip()
        if not text:
            raise ValueError("CSV content is required")
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            raise ValueError("CSV header row is required")
        headers = {h.strip().lower() for h in reader.fieldnames if h}
        if "amount_usd" not in headers:
            raise ValueError("CSV must include an 'amount_usd' column")

        imported: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for idx, raw in enumerate(reader, start=2):
            row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
            try:
                imported.append(
                    self.log_entry(
                        amount_usd=row.get("amount_usd") or 0,
                        kind=row.get("kind") or "manual",
                        description=row.get("description") or "",
                        affiliate_slug=row.get("affiliate_slug") or "",
                        guide_slug=row.get("guide_slug") or "",
                        utm_source=row.get("utm_source") or "",
                        occurred_at=row.get("occurred_at") or "",
                    )
                )
            except ValueError as exc:
                errors.append({"line": idx, "error": str(exc)})
        if not imported and errors:
            raise ValueError("No valid revenue rows found: " + errors[0]["error"])
        return {"imported": len(imported), "errors": errors, "entries": imported, "summary": self.summary()}

    def summary(self) -> dict[str, Any]:
        with self.db.session() as conn:
            paid = conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0.0) FROM orders WHERE status = 'paid' AND mode = 'live'"
            ).fetchone()[0]
            manual = conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0.0) FROM revenue_entries WHERE kind = 'manual'"
            ).fetchone()[0]
            commissions = conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0.0) FROM revenue_entries WHERE kind = 'affiliate_commission'"
            ).fetchone()[0]
            deposits = conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0.0) FROM revenue_entries WHERE kind IN ('deposit', 'service_payment')"
            ).fetchone()[0]
            entries = conn.execute("SELECT COUNT(*) FROM revenue_entries").fetchone()[0]
        paid_f = round(float(paid), 2)
        manual_f = round(float(manual), 2)
        commission_f = round(float(commissions), 2)
        deposit_f = round(float(deposits), 2)
        return {
            "paid_order_revenue_usd": paid_f,
            "manual_revenue_usd": manual_f,
            "affiliate_commission_usd": commission_f,
            "lead_deposit_revenue_usd": deposit_f,
            "manual_and_commission_usd": round(manual_f + commission_f, 2),
            "verified_revenue_usd": round(paid_f + manual_f + commission_f, 2),
            "entries_total": int(entries),
            "links_by_earnings": self.rank_links(),
            "guides_by_earnings": self.rank_guides(),
            "by_utm_source": self.rank_utm_sources(),
        }

    def rank_links(self) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                """
                SELECT l.slug, l.label, l.click_count,
                       COALESCE(SUM(r.amount_usd), 0.0) AS earnings_usd
                FROM affiliate_links l
                LEFT JOIN revenue_entries r ON r.affiliate_slug = l.slug
                GROUP BY l.id
                ORDER BY earnings_usd DESC, l.click_count DESC, l.id ASC
                """
            ).fetchall()
        return [
            {
                "slug": r["slug"],
                "label": r["label"],
                "click_count": int(r["click_count"]),
                "earnings_usd": round(float(r["earnings_usd"]), 2),
            }
            for r in rows
        ]

    def rank_guides(self) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                """
                SELECT g.slug, g.title, g.status,
                       COALESCE(SUM(r.amount_usd), 0.0) AS earnings_usd
                FROM affiliate_guides g
                LEFT JOIN revenue_entries r ON r.guide_slug = g.slug
                GROUP BY g.id
                ORDER BY earnings_usd DESC, g.id DESC
                """
            ).fetchall()
        return [
            {
                "slug": r["slug"],
                "title": r["title"],
                "status": r["status"],
                "earnings_usd": round(float(r["earnings_usd"]), 2),
            }
            for r in rows
        ]

    def rank_utm_sources(self) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                """
                SELECT CASE WHEN utm_source = '' THEN '(none)' ELSE utm_source END AS utm_source,
                       COUNT(*) AS entries,
                       COALESCE(SUM(amount_usd), 0.0) AS earnings_usd
                FROM revenue_entries
                GROUP BY 1
                ORDER BY earnings_usd DESC
                """
            ).fetchall()
        return [
            {
                "utm_source": r["utm_source"],
                "entries": int(r["entries"]),
                "earnings_usd": round(float(r["earnings_usd"]), 2),
            }
            for r in rows
        ]

    def _link_exists(self, slug: str) -> bool:
        with self.db.session() as conn:
            row = conn.execute("SELECT id FROM affiliate_links WHERE slug = ?", (slug,)).fetchone()
            return row is not None

    def _guide_exists(self, slug: str) -> bool:
        with self.db.session() as conn:
            row = conn.execute("SELECT id FROM affiliate_guides WHERE slug = ?", (slug,)).fetchone()
            return row is not None

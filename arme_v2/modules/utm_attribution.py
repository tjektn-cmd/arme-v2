"""Closed-loop UTM campaign tracker linking media/Postiz jobs to clicks and revenue."""

from __future__ import annotations

from typing import Any

from ..db import Database, utc_now
from .affiliate import is_valid_slug


class UtmAttributionService:
    def __init__(self, db: Database) -> None:
        self.db = db

    def create_campaign(
        self,
        name: str,
        utm_source: str = "",
        utm_medium: str = "",
        utm_campaign: str = "",
        utm_content: str = "",
        affiliate_slug: str = "",
        media_job_id: int | None = None,
        postiz_post_id: int | None = None,
    ) -> dict[str, Any]:
        cleaned_name = (name or "").strip()
        campaign_key = (utm_campaign or cleaned_name).strip()[:120]
        if not cleaned_name:
            raise ValueError("name is required")
        if not campaign_key:
            raise ValueError("utm_campaign is required")
        slug = (affiliate_slug or "").strip().lower()
        if slug and not is_valid_slug(slug):
            raise ValueError("affiliate_slug is invalid")
        now = utc_now()
        with self.db.session() as conn:
            cur = conn.execute(
                """
                INSERT INTO utm_campaigns
                    (name, utm_source, utm_medium, utm_campaign, utm_content,
                     affiliate_slug, media_job_id, postiz_post_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cleaned_name[:200],
                    (utm_source or "").strip()[:120],
                    (utm_medium or "").strip()[:120],
                    campaign_key,
                    (utm_content or "").strip()[:120],
                    slug,
                    int(media_job_id) if media_job_id else None,
                    int(postiz_post_id) if postiz_post_id else None,
                    now,
                ),
            )
            campaign_id = int(cur.lastrowid)
        return self.get_campaign(campaign_id)  # type: ignore[return-value]

    def get_campaign(self, campaign_id: int) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM utm_campaigns WHERE id = ?", (int(campaign_id),)).fetchone()
        return dict(row) if row else None

    def list_campaigns(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM utm_campaigns ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def attach_postiz_post(self, campaign_id: int, postiz_post_id: int) -> None:
        with self.db.session() as conn:
            conn.execute(
                "UPDATE utm_campaigns SET postiz_post_id = ? WHERE id = ?",
                (int(postiz_post_id), int(campaign_id)),
            )

    def performance(self, campaign_id: int | None = None) -> dict[str, Any]:
        campaigns = [self.get_campaign(campaign_id)] if campaign_id is not None else self.list_campaigns()
        campaigns = [c for c in campaigns if c]
        rows = [self._score(c) for c in campaigns]
        if campaign_id is not None:
            if not rows:
                raise KeyError(f"Campaign {campaign_id} not found")
            return {"campaign": rows[0]}
        return {"campaigns": rows}

    def _score(self, campaign: dict[str, Any]) -> dict[str, Any]:
        source = campaign.get("utm_source") or ""
        medium = campaign.get("utm_medium") or ""
        name = campaign.get("utm_campaign") or ""
        content = campaign.get("utm_content") or ""
        slug = campaign.get("affiliate_slug") or ""
        with self.db.session() as conn:
            click_sql = "SELECT COUNT(*) FROM affiliate_clicks WHERE utm_campaign = ?"
            click_params: list[Any] = [name]
            if source:
                click_sql += " AND utm_source = ?"
                click_params.append(source)
            if slug:
                click_sql += " AND slug = ?"
                click_params.append(slug)
            clicks = int(conn.execute(click_sql, click_params).fetchone()[0])

            rev_sql = "SELECT COALESCE(SUM(amount_usd), 0.0) FROM revenue_entries WHERE 1=1"
            rev_params: list[Any] = []
            if slug:
                rev_sql += " AND affiliate_slug = ?"
                rev_params.append(slug)
            if source:
                rev_sql += " AND utm_source = ?"
                rev_params.append(source)
            try:
                campaign_rev_sql = rev_sql + " AND utm_campaign = ?"
                revenue = float(conn.execute(campaign_rev_sql, (*rev_params, name)).fetchone()[0])
            except Exception:
                revenue = float(conn.execute(rev_sql, rev_params).fetchone()[0]) if rev_params else 0.0

        revenue = round(float(revenue), 2)
        rate = round((revenue / clicks), 4) if clicks else 0.0
        warning = ""
        if clicks >= 1 and revenue <= 0:
            warning = "Clicks recorded with no verified revenue yet"
        return {
            **campaign,
            "clicks": clicks,
            "revenue_usd": revenue,
            "revenue_per_click": rate,
            "utm_medium": medium,
            "utm_content": content,
            "warning": warning,
        }

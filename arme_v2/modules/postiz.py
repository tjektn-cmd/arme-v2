"""Postiz distribution adapter.

Dry-run is the default and never performs a network call. Live schedule/publish
to YouTube or other social platforms is queued for Governance approval first.
"""

from __future__ import annotations

import json
import os
from typing import Any

import httpx

from ..config import Settings
from ..db import Database, utc_now
from ..governance import GovernanceGate
from ..logging_utils import get_logger
from .affiliate import is_valid_slug
from .crew import BANNED_PHRASES
from .distribution import build_utm_url
from .utm_attribution import UtmAttributionService

log = get_logger("arme_v2.postiz")

POSTIZ_SCHEDULE_ACTION = "postiz_schedule_post"
DEFAULT_POSTIZ_BASE_URL = "https://api.postiz.com"


class PostizService:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        gate: GovernanceGate,
        attribution: UtmAttributionService,
    ) -> None:
        self.db = db
        self.settings = settings
        self.gate = gate
        self.attribution = attribution
        self.gate.register_executor(POSTIZ_SCHEDULE_ACTION, self._execute_live_schedule)

    @property
    def configured(self) -> bool:
        return bool(self.settings.postiz_api_key)

    def network_allowed(self) -> bool:
        if not self.configured:
            return False
        if self.settings.postiz_dry_run:
            return False
        if os.getenv("PYTEST_CURRENT_TEST"):
            return False
        if os.getenv("ARME_TESTING", "").lower() in ("1", "true", "yes"):
            return False
        return True

    def schedule_post(
        self,
        content: str,
        platform: str = "youtube",
        integration_id: str = "",
        affiliate_slug: str = "",
        utm_source: str = "",
        utm_medium: str = "social",
        utm_campaign: str = "",
        utm_content: str = "",
        media_job_id: int | None = None,
        dry_run: bool = True,
        scheduled_at: str = "",
    ) -> dict[str, Any]:
        text = (content or "").strip()
        if not text:
            raise ValueError("content is required")
        hits = [p for p in BANNED_PHRASES if p in text.lower()]
        if hits:
            raise ValueError("Post copy failed Red Team review: " + ", ".join(hits))
        slug = (affiliate_slug or "").strip().lower()
        if slug and not is_valid_slug(slug):
            raise ValueError("affiliate_slug is invalid")
        campaign_name = (utm_campaign or slug or "postiz").strip()[:120]
        utm_url = ""
        if slug:
            utm_url = build_utm_url(
                self.settings.public_base_url,
                f"/go/{slug}",
                utm_source=utm_source or platform or "postiz",
                utm_medium=utm_medium or "social",
                utm_campaign=campaign_name,
                utm_content=utm_content,
            )
            if utm_url not in text:
                text = text.rstrip() + "\n" + utm_url

        campaign = self.attribution.create_campaign(
            name=campaign_name,
            utm_source=utm_source or platform or "postiz",
            utm_medium=utm_medium or "social",
            utm_campaign=campaign_name,
            utm_content=utm_content,
            affiliate_slug=slug,
            media_job_id=media_job_id,
        )
        payload = {
            "content": text,
            "platform": (platform or "youtube").strip()[:40] or "youtube",
            "integration_id": (integration_id or "").strip(),
            "utm_url": utm_url,
            "scheduled_at": scheduled_at,
            "campaign_id": campaign["id"],
        }
        now = utc_now()
        with self.db.session() as conn:
            cur = conn.execute(
                """
                INSERT INTO postiz_posts
                    (campaign_id, platform, content, utm_url, status, dry_run, approval_id,
                     external_id, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, NULL, '', ?, ?)
                """,
                (
                    campaign["id"],
                    payload["platform"],
                    text,
                    utm_url,
                    "dry_run" if dry_run or self.settings.postiz_dry_run or not self.configured else "pending_approval",
                    1 if dry_run or self.settings.postiz_dry_run or not self.configured else 0,
                    json.dumps(payload),
                    now,
                ),
            )
            post_id = int(cur.lastrowid)
        self.attribution.attach_postiz_post(campaign["id"], post_id)

        live_requested = (not dry_run) and (not self.settings.postiz_dry_run) and self.configured
        if not live_requested:
            post = self.get_post(post_id)
            return {
                "post": post,
                "campaign": campaign,
                "dry_run": True,
                "posted": False,
                "status": "dry_run",
                "approval": None,
            }

        approval = self.gate.request_approval(
            action_type=POSTIZ_SCHEDULE_ACTION,
            module="media_factory",
            summary=f"Schedule Postiz {payload['platform']} post for campaign '{campaign_name}'",
            payload={"post_id": post_id, **payload},
            estimated_cost_usd=0.0,
        )
        with self.db.session() as conn:
            conn.execute(
                "UPDATE postiz_posts SET status = 'pending_approval', approval_id = ? WHERE id = ?",
                (approval["id"], post_id),
            )
        return {
            "post": self.get_post(post_id),
            "campaign": campaign,
            "dry_run": False,
            "posted": False,
            "status": "approval_required",
            "approval": approval,
        }

    def list_posts(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM postiz_posts ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        return [self._row(r) for r in rows]

    def get_post(self, post_id: int) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM postiz_posts WHERE id = ?", (int(post_id),)).fetchone()
        return self._row(row) if row else None

    def status(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "dry_run": bool(self.settings.postiz_dry_run),
            "base_url_configured": bool(self.settings.postiz_base_url),
        }

    def _execute_live_schedule(self, payload: dict[str, Any], approval_id: str) -> dict[str, Any]:
        post_id = int(payload["post_id"])
        post = self.get_post(post_id)
        if not post:
            raise KeyError(f"Postiz post {post_id} not found")
        if not self.network_allowed():
            # Tests delete PYTEST_CURRENT_TEST to exercise the mocked live path.
            if os.getenv("PYTEST_CURRENT_TEST") or self.settings.postiz_dry_run or not self.configured:
                with self.db.session() as conn:
                    conn.execute(
                        "UPDATE postiz_posts SET status = 'approved_dry_run' WHERE id = ?",
                        (post_id,),
                    )
                return {
                    "posted": False,
                    "status": "dry_run",
                    "reason": "dry_run_or_test_mode",
                    "approval_id": approval_id,
                }

        base = (self.settings.postiz_base_url or DEFAULT_POSTIZ_BASE_URL).rstrip("/")
        url = f"{base}/public/v1/posts"
        body = {
            "type": "schedule" if payload.get("scheduled_at") else "now",
            "date": payload.get("scheduled_at") or utc_now(),
            "shortLink": False,
            "tags": [],
            "posts": [
                {
                    "integration": {"id": payload.get("integration_id") or ""},
                    "value": [{"content": payload.get("content") or post["content"], "image": []}],
                    "settings": {"__type": payload.get("platform") or "youtube"},
                }
            ],
        }
        try:
            response = httpx.post(
                url,
                headers={
                    "Authorization": self.settings.postiz_api_key,
                    "Content-Type": "application/json",
                },
                json=body,
                timeout=15.0,
            )
            response.raise_for_status()
            data = {}
            try:
                parsed = response.json()
                if isinstance(parsed, dict):
                    data = parsed
            except Exception:
                data = {}
            external_id = str(data.get("id") or data.get("postId") or "")
        except Exception as exc:
            redacted = str(exc).replace(self.settings.postiz_api_key, "[REDACTED]")
            with self.db.session() as conn:
                conn.execute(
                    "UPDATE postiz_posts SET status = 'failed' WHERE id = ?",
                    (post_id,),
                )
            log.warning("Postiz live schedule failed", extra={"extra_fields": {"error": redacted}})
            raise RuntimeError("Postiz live schedule failed") from exc

        with self.db.session() as conn:
            conn.execute(
                "UPDATE postiz_posts SET status = 'scheduled', dry_run = 0, external_id = ? WHERE id = ?",
                (external_id, post_id),
            )
        return {
            "posted": True,
            "status": "scheduled",
            "external_id": external_id,
            "post_id": post_id,
            "approval_id": approval_id,
        }

    @staticmethod
    def _row(row: Any) -> dict[str, Any]:
        item = dict(row)
        item["dry_run"] = bool(item.get("dry_run"))
        try:
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
        except json.JSONDecodeError:
            item["payload"] = {}
        return item

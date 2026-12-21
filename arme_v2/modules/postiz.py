"""Postiz distribution adapter.

Dry-run is the default and never performs a network call. Live schedule/publish
from the Advanced Postiz panel is queued for Governance approval first.
Autopilot Approve can dispatch directly after the operator already approved
the Autopilot card.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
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
PINTEREST_DOMINANT_COLOR = "#0F172A"
PINTEREST_CONTENT_LIMIT = 500
PINTEREST_TITLE_LIMIT = 100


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

    def upload_media(self, file_path: Path) -> dict[str, Any]:
        path = Path(file_path)
        if not path.is_file():
            raise ValueError(f"Pin graphic not found: {path.name}")
        if not self.network_allowed():
            return {
                "id": f"dry-run-{path.name}",
                "path": f"dry-run://media/pins/{path.name}",
                "dry_run": True,
            }

        base = (self.settings.postiz_base_url or DEFAULT_POSTIZ_BASE_URL).rstrip("/")
        url = f"{base}/public/v1/upload"
        try:
            with path.open("rb") as handle:
                response = httpx.post(
                    url,
                    headers={"Authorization": self.settings.postiz_api_key},
                    files={"file": (path.name, handle, "image/png")},
                    timeout=30.0,
                )
            response.raise_for_status()
            data = response.json()
        except Exception as exc:
            redacted = self._redact(str(exc))
            log.warning("Postiz media upload failed", extra={"extra_fields": {"error": redacted}})
            raise RuntimeError("Postiz media upload failed") from exc

        if not isinstance(data, dict):
            raise RuntimeError("Postiz media upload returned an unexpected response")
        media_id = str(data.get("id") or "").strip()
        media_path = str(data.get("path") or "").strip()
        if not media_id or not media_path:
            raise RuntimeError("Postiz media upload did not return id and path")
        return {"id": media_id, "path": media_path}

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
        bypass_governance: bool = False,
        settings_extra: dict[str, Any] | None = None,
        media: list[dict[str, Any]] | None = None,
        title: str = "",
        link: str = "",
        board: str = "",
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
        chosen_platform = (platform or self.settings.postiz_default_platform or "youtube").strip()[:40] or "youtube"
        campaign_name = (utm_campaign or slug or "postiz").strip()[:120]
        utm_url = ""
        if slug:
            utm_url = build_utm_url(
                self.settings.public_base_url,
                f"/go/{slug}",
                utm_source=utm_source or chosen_platform or "postiz",
                utm_medium=utm_medium or "social",
                utm_campaign=campaign_name,
                utm_content=utm_content,
            )
            if utm_url not in text:
                text = text.rstrip() + "\n" + utm_url

        if chosen_platform == "pinterest":
            text = text[:PINTEREST_CONTENT_LIMIT]

        campaign = self.attribution.create_campaign(
            name=campaign_name,
            utm_source=utm_source or chosen_platform or "postiz",
            utm_medium=utm_medium or "social",
            utm_campaign=campaign_name,
            utm_content=utm_content,
            affiliate_slug=slug,
            media_job_id=media_job_id,
        )
        resolved_integration = (integration_id or self.settings.postiz_default_integration_id or "").strip()
        resolved_board = (board or (settings_extra or {}).get("board") or self.settings.postiz_pinterest_board_id or "").strip()
        resolved_title = (title or (settings_extra or {}).get("title") or "").strip()[:PINTEREST_TITLE_LIMIT]
        resolved_link = (link or (settings_extra or {}).get("link") or utm_url or "").strip()
        media_items = [item for item in (media or []) if isinstance(item, dict) and item.get("id") and item.get("path")]
        payload = {
            "content": text,
            "platform": chosen_platform,
            "integration_id": resolved_integration,
            "utm_url": utm_url,
            "scheduled_at": scheduled_at,
            "campaign_id": campaign["id"],
            "media": media_items,
            "settings_extra": dict(settings_extra or {}),
            "title": resolved_title,
            "link": resolved_link,
            "board": resolved_board,
        }
        live_requested = (not dry_run) and (not self.settings.postiz_dry_run) and self.configured
        if live_requested:
            self._validate_live_payload(payload)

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
                    utm_url or resolved_link,
                    "dry_run" if not live_requested else ("dispatching" if bypass_governance else "pending_approval"),
                    0 if live_requested else 1,
                    json.dumps(payload),
                    now,
                ),
            )
            post_id = int(cur.lastrowid)
        self.attribution.attach_postiz_post(campaign["id"], post_id)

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

        if bypass_governance:
            result = self._execute_live_schedule({"post_id": post_id, **payload}, approval_id="")
            return {
                "post": self.get_post(post_id),
                "campaign": campaign,
                "dry_run": False,
                "posted": bool(result.get("posted")),
                "status": result.get("status") or "scheduled",
                "approval": None,
                "external_id": result.get("external_id") or "",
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
        dry_run = bool(self.settings.postiz_dry_run) or not self.configured
        platform = (self.settings.postiz_default_platform or "pinterest").strip().lower() or "pinterest"
        if dry_run:
            mode_label = "Postiz: Dry-run"
        elif platform == "pinterest":
            mode_label = "Postiz: Live (Pinterest)"
        else:
            mode_label = f"Postiz: Live ({platform})"
        return {
            "configured": self.configured,
            "dry_run": bool(self.settings.postiz_dry_run),
            "base_url_configured": bool(self.settings.postiz_base_url),
            "platform": platform,
            "integration_configured": bool(self.settings.postiz_default_integration_id),
            "board_configured": bool(self.settings.postiz_pinterest_board_id),
            "mode_label": mode_label,
        }

    def _validate_live_payload(self, payload: dict[str, Any]) -> None:
        platform = str(payload.get("platform") or "").strip().lower()
        if platform != "pinterest":
            return
        integration_id = str(payload.get("integration_id") or "").strip()
        board = str(payload.get("board") or "").strip()
        media = payload.get("media") or []
        missing: list[str] = []
        if not integration_id:
            missing.append("POSTIZ_DEFAULT_INTEGRATION_ID (Pinterest channel id)")
        if not board:
            missing.append("POSTIZ_PINTEREST_BOARD_ID")
        elif not board.isdigit():
            raise ValueError(
                "POSTIZ_PINTEREST_BOARD_ID must be the numeric Pinterest board id (digits only)"
            )
        if not media:
            missing.append("an uploaded Pin graphic (Postiz media id/path)")
        if missing:
            raise ValueError(
                "Live Pinterest posting is misconfigured. Set " + ", ".join(missing) + "."
            )

    def _execute_live_schedule(self, payload: dict[str, Any], approval_id: str) -> dict[str, Any]:
        post_id = int(payload["post_id"])
        post = self.get_post(post_id)
        if not post:
            raise KeyError(f"Postiz post {post_id} not found")
        stored = post.get("payload") or {}
        merged = {**stored, **payload}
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

        self._validate_live_payload(merged)
        body = self._build_live_body(merged, post)
        base = (self.settings.postiz_base_url or DEFAULT_POSTIZ_BASE_URL).rstrip("/")
        url = f"{base}/public/v1/posts"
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
            parsed: Any = {}
            try:
                parsed = response.json()
            except Exception:
                parsed = {}
            external_id = parse_postiz_external_id(parsed)
        except Exception as exc:
            redacted = self._redact(str(exc))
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

    def _build_live_body(self, payload: dict[str, Any], post: dict[str, Any]) -> dict[str, Any]:
        platform = str(payload.get("platform") or post.get("platform") or "youtube").strip() or "youtube"
        content = str(payload.get("content") or post.get("content") or "")
        if platform == "pinterest":
            content = content[:PINTEREST_CONTENT_LIMIT]
        media = []
        for item in payload.get("media") or []:
            if isinstance(item, dict) and item.get("id") and item.get("path"):
                media.append({"id": item["id"], "path": item["path"]})
        settings = dict(payload.get("settings_extra") or {})
        settings["__type"] = platform
        if platform == "pinterest":
            title = str(payload.get("title") or settings.get("title") or "")[:PINTEREST_TITLE_LIMIT]
            board = str(payload.get("board") or settings.get("board") or self.settings.postiz_pinterest_board_id or "")
            link = str(payload.get("link") or settings.get("link") or payload.get("utm_url") or post.get("utm_url") or "")
            settings = {
                "__type": "pinterest",
                "board": board,
                "title": title,
                "link": link,
                "dominant_color": str(settings.get("dominant_color") or PINTEREST_DOMINANT_COLOR),
            }
        integration_id = str(
            payload.get("integration_id") or self.settings.postiz_default_integration_id or ""
        ).strip()
        return {
            "type": "schedule" if payload.get("scheduled_at") else "now",
            "date": payload.get("scheduled_at") or utc_now(),
            "shortLink": False,
            "tags": [],
            "posts": [
                {
                    "integration": {"id": integration_id},
                    "value": [{"content": content, "image": media}],
                    "settings": settings,
                }
            ],
        }

    def _redact(self, message: str) -> str:
        key = self.settings.postiz_api_key or ""
        if key:
            return message.replace(key, "[REDACTED]")
        return message

    @staticmethod
    def _row(row: Any) -> dict[str, Any]:
        item = dict(row)
        item["dry_run"] = bool(item.get("dry_run"))
        try:
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
        except json.JSONDecodeError:
            item["payload"] = {}
        return item


def parse_postiz_external_id(data: Any) -> str:
    """Extract Postiz post id from a list or dict create-post response."""
    if isinstance(data, list):
        if not data:
            return ""
        first = data[0]
        if isinstance(first, dict):
            return str(first.get("postId") or first.get("id") or "")
        return ""
    if isinstance(data, dict):
        return str(data.get("postId") or data.get("id") or "")
    return ""

"""Public guide index, sitemap, UTM builder, and governed social post drafts."""

from __future__ import annotations

import html
import json
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

from ..config import Settings
from ..db import Database, utc_now
from ..governance import GovernanceGate
from ..logging_utils import get_logger
from .affiliate import AffiliateService, is_valid_slug
from .crew import BANNED_PHRASES, FTC_DISCLOSURE_TEXT, CrewService
from .niche_builder import NicheBuilderService

log = get_logger("arme_v2.distribution")

SOCIAL_REVIEW_ACTION = "review_social_draft"


def build_utm_url(
    base_url: str,
    path: str,
    *,
    utm_source: str = "",
    utm_medium: str = "",
    utm_campaign: str = "",
    utm_content: str = "",
) -> str:
    root = (base_url or "").rstrip("/")
    clean_path = path if path.startswith("/") else f"/{path}"
    params = {}
    if utm_source:
        params["utm_source"] = utm_source.strip()[:120]
    if utm_medium:
        params["utm_medium"] = utm_medium.strip()[:120]
    if utm_campaign:
        params["utm_campaign"] = utm_campaign.strip()[:120]
    if utm_content:
        params["utm_content"] = utm_content.strip()[:120]
    query = urlencode(params)
    if root:
        return f"{root}{clean_path}" + (f"?{query}" if query else "")
    return clean_path + (f"?{query}" if query else "")


class DistributionService:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        affiliate: AffiliateService,
        niche_builder: NicheBuilderService,
        crew: CrewService,
        gate: GovernanceGate,
    ) -> None:
        self.db = db
        self.settings = settings
        self.affiliate = affiliate
        self.niche_builder = niche_builder
        self.crew = crew
        self.gate = gate
        self.gate.register_executor(SOCIAL_REVIEW_ACTION, self._execute_review_social_draft)

    def published_guides(self) -> list[dict[str, Any]]:
        return [g for g in self.affiliate.list_guides() if g.get("status") == "published"]

    def published_storefronts(self) -> list[dict[str, Any]]:
        return [s for s in self.niche_builder.list_storefronts(limit=500) if s.get("status") == "published"]

    def guides_index_html(self) -> str:
        guides = self.published_guides()
        items = []
        for guide in guides:
            items.append(
                "<li>"
                f'<a href="/guides/{html.escape(guide["slug"], quote=True)}">{html.escape(guide["title"])}</a>'
                f'<p class="muted">{html.escape(guide.get("summary") or "")}</p>'
                "</li>"
            )
        listing = "".join(items) or "<li>No published guides yet.</li>"
        return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Published guides</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background:#0b1120; color:#f1f5f9;
      max-width: 760px; margin: 2.5rem auto; padding: 0 1.25rem; line-height: 1.6; }}
    a {{ color: #38bdf8; }}
    .muted {{ color: #94a3b8; }}
    li {{ margin-bottom: 1rem; }}
  </style>
</head>
<body>
  <h1>Published guides</h1>
  <p class="muted">Only guides that passed Red Team review and Governance approval are listed.</p>
  <ul>{listing}</ul>
</body>
</html>
"""

    def sitemap_xml(self) -> str:
        base = (self.settings.public_base_url or "").rstrip("/")
        urls: list[str] = [f"{base}/guides"]
        for guide in self.published_guides():
            urls.append(f"{base}/guides/{guide['slug']}")
        for shop in self.published_storefronts():
            urls.append(f"{base}/storefronts/{shop['slug']}/index.html")
        parts = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
        ]
        for loc in urls:
            parts.append(f"  <url><loc>{html.escape(loc)}</loc></url>")
        parts.append("</urlset>")
        return "\n".join(parts) + "\n"

    def build_guide_utm(
        self,
        slug: str,
        utm_source: str = "",
        utm_medium: str = "",
        utm_campaign: str = "",
        utm_content: str = "",
    ) -> dict[str, Any]:
        guide = self._require_published_guide(slug)
        url = build_utm_url(
            self.settings.public_base_url,
            f"/guides/{guide['slug']}",
            utm_source=utm_source,
            utm_medium=utm_medium or "social",
            utm_campaign=utm_campaign or guide["slug"],
            utm_content=utm_content,
        )
        return {"slug": guide["slug"], "url": url, "guide": {"slug": guide["slug"], "title": guide["title"]}}

    def create_social_draft(
        self,
        slug: str,
        platform: str = "generic",
        utm_source: str = "",
        utm_medium: str = "social",
        utm_campaign: str = "",
    ) -> dict[str, Any]:
        guide = self._require_published_guide(slug)
        utm = self.build_guide_utm(
            slug,
            utm_source=utm_source or platform or "social",
            utm_medium=utm_medium or "social",
            utm_campaign=utm_campaign or guide["slug"],
        )
        body = (
            f"{guide['title']}\n\n"
            f"{guide.get('summary') or 'A practical comparison guide for local service businesses.'}\n\n"
            f"Read the guide: {utm['url']}\n\n"
            f"{FTC_DISCLOSURE_TEXT}\n"
            "This is a draft for operator review. It is not posted automatically."
        )
        audit = self.audit_social_copy(body, utm["url"], guide["slug"])
        now = utc_now()
        with self.db.session() as conn:
            cur = conn.execute(
                """
                INSERT INTO social_drafts
                    (guide_slug, platform, body, utm_url, red_team_passed, red_team_notes, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'draft', ?)
                """,
                (
                    guide["slug"],
                    (platform or "generic").strip()[:40] or "generic",
                    body,
                    utm["url"],
                    1 if audit["passed"] else 0,
                    json.dumps(audit),
                    now,
                ),
            )
            draft_id = int(cur.lastrowid)
        draft = self.get_draft(draft_id)
        approval = None
        if audit["passed"]:
            approval = self.gate.request_approval(
                action_type=SOCIAL_REVIEW_ACTION,
                module="affiliate",
                summary=f"Review social draft for published guide '{guide['title']}' ({guide['slug']})",
                payload={"draft_id": draft_id, "guide_slug": guide["slug"], "platform": platform},
                estimated_cost_usd=0.0,
            )
            with self.db.session() as conn:
                conn.execute(
                    "UPDATE social_drafts SET status = 'pending_approval', approval_id = ? WHERE id = ?",
                    (approval["id"], draft_id),
                )
            draft = self.get_draft(draft_id)
        self.crew.cortex.remember(
            "distribution",
            f"social:{guide['slug']}",
            json.dumps({"draft_id": draft_id, "passed": audit["passed"]}),
            "queued" if approval else "red_team_failed",
        )
        return {"draft": draft, "red_team": audit, "approval": approval, "utm": utm}

    def audit_social_copy(self, body: str, utm_url: str, slug: str) -> dict[str, Any]:
        text = (body or "").lower()
        checks: dict[str, dict[str, Any]] = {}
        hits = [p for p in BANNED_PHRASES if p in text]
        checks["no_hype_or_income_claims"] = {
            "passed": not hits,
            "detail": "No banned phrases" if not hits else "Banned/hype phrases found: " + ", ".join(hits),
        }
        disclosure_ok = "affiliate" in text and ("commission" in text or "disclosure" in text)
        checks["ftc_disclosure"] = {
            "passed": disclosure_ok,
            "detail": "Affiliate disclosure present" if disclosure_ok else "Missing affiliate disclosure",
        }
        link_ok = f"/guides/{slug}" in (body or "") or (utm_url and utm_url in (body or ""))
        checks["guide_link_present"] = {
            "passed": bool(link_ok),
            "detail": "Draft includes the published guide URL" if link_ok else "Draft is missing the guide URL",
        }
        checks["draft_only"] = {
            "passed": "not posted automatically" in text or "draft" in text,
            "detail": "Draft states it is not auto-posted",
        }
        passed = all(c["passed"] for c in checks.values())
        return {"passed": passed, "checks": checks}

    def list_drafts(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM social_drafts ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["red_team_passed"] = bool(item["red_team_passed"])
            out.append(item)
        return out

    def get_draft(self, draft_id: int) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM social_drafts WHERE id = ?", (int(draft_id),)).fetchone()
        if not row:
            return None
        item = dict(row)
        item["red_team_passed"] = bool(item["red_team_passed"])
        return item

    def _require_published_guide(self, slug: str) -> dict[str, Any]:
        if not is_valid_slug(slug):
            raise KeyError("Guide not found")
        guide = self.affiliate.get_guide(slug)
        if not guide:
            raise KeyError(f"Guide '{slug}' not found")
        if guide["status"] != "published":
            raise PermissionError(f"Guide '{slug}' is not published")
        return guide

    def _execute_review_social_draft(self, payload: dict[str, Any], approval_id: str) -> dict[str, Any]:
        draft_id = int(payload["draft_id"])
        draft = self.get_draft(draft_id)
        if not draft:
            raise KeyError(f"Social draft {draft_id} not found")
        with self.db.session() as conn:
            conn.execute(
                "UPDATE social_drafts SET status = 'approved_for_manual_post' WHERE id = ?",
                (draft_id,),
            )
        log.info(
            "Social draft approved for manual posting only",
            extra={"extra_fields": {"draft_id": draft_id, "approval_id": approval_id}},
        )
        return {
            "draft_id": draft_id,
            "status": "approved_for_manual_post",
            "posted": False,
            "note": "Operator approved the draft for manual posting. Nothing was published or sent.",
        }


def absolute_url(base: str, path: str) -> str:
    parts = urlsplit(path)
    if parts.scheme and parts.netloc:
        return path
    return urlunsplit(("", "", path, "", "")) if not base else f"{base.rstrip('/')}{path}"

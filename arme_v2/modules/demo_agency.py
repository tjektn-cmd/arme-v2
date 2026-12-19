"""Local-Business Demo Agency pipeline.

Operator-triggered flow:
1. Select Local Sweep leads tagged no_website or needs_upgrade
2. Build a private Niche Builder preview storefront per lead
3. Red Team the preview HTML and outreach copy
4. Queue outreach drafts (with preview URL) into Governance
"""

from __future__ import annotations

from typing import Any

from ..config import Settings
from ..db import Database
from ..logging_utils import get_logger
from .crew import CrewService
from .local_sweep import LocalSweepService
from .niche_builder import NicheBuilderService, _slugify
from .outreach import MAX_BATCH_SIZE, OutreachService, build_honest_pitch, normalize_email
from .toggles import ModuleToggleService

log = get_logger("arme_v2.demo_agency")

DEMO_TARGETING = ("no_website", "needs_upgrade")


class DemoAgencyService:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        local_sweep: LocalSweepService,
        niche_builder: NicheBuilderService,
        outreach: OutreachService,
        crew: CrewService,
        toggles: ModuleToggleService,
        pulse: Any = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.local_sweep = local_sweep
        self.niche_builder = niche_builder
        self.outreach = outreach
        self.crew = crew
        self.toggles = toggles
        self.pulse = pulse

    def run(
        self,
        lead_ids: list[int] | None = None,
        dry_run: bool = True,
        max_leads: int = MAX_BATCH_SIZE,
    ) -> dict[str, Any]:
        self.toggles.require_enabled("niche_builder")
        self.toggles.require_enabled("outreach")
        self.toggles.require_enabled("crew")

        cap = max(1, min(int(max_leads or MAX_BATCH_SIZE), MAX_BATCH_SIZE))
        leads = self._select_leads(lead_ids)
        skipped: list[dict[str, Any]] = []
        built: list[dict[str, Any]] = []
        drafts: list[dict[str, Any]] = []

        for lead in leads:
            email = normalize_email(str(lead.get("email") or ""))
            if not email:
                skipped.append({"lead_id": lead.get("id"), "reason": "missing_email"})
                continue
            if str(lead.get("status") or "new") != "new":
                skipped.append({"lead_id": lead.get("id"), "reason": "already_contacted", "status": lead.get("status")})
                continue
            if self.outreach.is_suppressed(email):
                skipped.append({"lead_id": lead.get("id"), "to": email, "reason": "suppressed"})
                continue
            if self.outreach.already_contacted(email):
                skipped.append({"lead_id": lead.get("id"), "to": email, "reason": "already_contacted"})
                continue
            if not self._is_demo_target(lead):
                skipped.append({"lead_id": lead.get("id"), "reason": "not_demo_target"})
                continue

            preview = self._build_preview(lead)
            preview_url = self._absolute_preview_url(preview["preview_url"])
            html_content = self.niche_builder.read_storefront_html(preview["storefront"]["slug"]) or ""
            pitch = self._pitch_for_lead(lead, preview_url)
            audit = self.crew.audit_demo_preview(html_content, pitch["body"], preview_url)
            record = {
                "lead_id": lead.get("id"),
                "name": lead.get("name"),
                "email": email,
                "storefront_slug": preview["storefront"]["slug"],
                "preview_url": preview_url,
                "preview_token": preview["preview_token"],
                "red_team": audit,
            }
            built.append(record)
            if not audit["passed"]:
                skipped.append({"lead_id": lead.get("id"), "reason": "red_team_failed", "checks": audit["checks"]})
                continue
            drafts.append(
                {
                    "to": email,
                    "name": lead.get("name") or email,
                    "subject": pitch["subject"],
                    "body": pitch["body"],
                    "lead_id": lead.get("id"),
                    "preview_url": preview_url,
                }
            )
            self._note_lead(int(lead["id"]), preview_url)

        queued = self.outreach.queue_governed_drafts(drafts, dry_run=dry_run)
        metrics = {
            "leads_considered": len(leads),
            "previews_built": len(built),
            "drafts_queued": queued.get("queued_count", 0),
            "skipped": len(skipped) + int(queued.get("skipped_count") or 0),
            "dry_run": bool(dry_run),
            "approval_id": (queued.get("approval") or {}).get("id"),
        }
        run = None
        if self.pulse is not None:
            run = self.pulse.record_pipeline_run("demo_agency", "completed", metrics)
        log.info("Demo agency pipeline finished", extra={"extra_fields": metrics})
        return {
            "status": queued.get("status"),
            "dry_run": bool(dry_run),
            "capped_at": cap,
            "previews": built,
            "outreach": queued,
            "skipped": skipped,
            "metrics": metrics,
            "run": run,
        }

    def _select_leads(self, lead_ids: list[int] | None) -> list[dict[str, Any]]:
        if lead_ids:
            return self.local_sweep.get_leads_by_ids(lead_ids)
        return [lead for lead in self.local_sweep.list_leads(limit=200) if self._is_demo_target(lead)]

    @staticmethod
    def _is_demo_target(lead: dict[str, Any]) -> bool:
        mode = str(lead.get("targeting_mode") or "").lower()
        if mode in DEMO_TARGETING:
            return True
        website = str(lead.get("website") or "")
        has_web = bool(lead.get("has_website")) or bool(website)
        if not has_web:
            return True
        if website and (not website.startswith("https://") or "facebook.com" in website.lower()):
            return True
        return False

    def _build_preview(self, lead: dict[str, Any]) -> dict[str, Any]:
        name = str(lead.get("name") or "Local Business")
        keyword = str(lead.get("keyword") or "local services")
        location = str(lead.get("location") or lead.get("address") or "")
        slug = f"demo-{int(lead['id'])}-{_slugify(name)}"[:80]
        products = [
            {
                "name": f"{keyword.title()} starter visit",
                "price_usd": 89.0,
                "supplier": name,
                "description": f"A simple first appointment for {name} customers in {location or 'your area'}.",
            },
            {
                "name": f"{keyword.title()} standard service",
                "price_usd": 149.0,
                "supplier": name,
                "description": "A clearly scoped service package customers can review before they call.",
            },
            {
                "name": "Maintenance plan",
                "price_usd": 29.0,
                "supplier": name,
                "description": "Optional recurring check-in so customers know what happens after the first visit.",
            },
        ]
        return self.niche_builder.build_storefront(
            niche=slug,
            title=f"{name} preview",
            subtitle=f"Private draft storefront prepared for {name}. Not published.",
            products=products,
            publish=False,
            slug=slug,
            template="store",
        )

    def _absolute_preview_url(self, path: str) -> str:
        base = (self.settings.public_base_url or "").rstrip("/")
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return f"{base}{path}"

    def _pitch_for_lead(self, lead: dict[str, Any], preview_url: str) -> dict[str, str]:
        name = str(lead.get("name") or "there")
        email = normalize_email(str(lead.get("email") or ""))
        offer = (
            f"I put together a private draft preview of a simple storefront for {name}: {preview_url} "
            "It is a mockup only and is not published. If it is useful, I can walk you through it."
        )
        pitch = build_honest_pitch(
            name,
            website=str(lead.get("website") or ""),
            offer=offer,
            unsubscribe_url=self.outreach._unsubscribe_url(email) if email else "",
            physical_address=self.settings.outreach_physical_address,
        )
        pitch["subject"] = f"Private preview draft for {name}"
        return pitch

    def _note_lead(self, lead_id: int, preview_url: str) -> None:
        lead = self.local_sweep.get_lead(lead_id)
        if not lead:
            return
        notes = str(lead.get("notes") or "")
        marker = f"preview:{preview_url}"
        if marker in notes:
            return
        updated = (notes + "\n" if notes else "") + marker
        self.local_sweep.update_lead(lead_id, notes=updated)

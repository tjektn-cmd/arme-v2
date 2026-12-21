"""Chained Autopilot pipeline for ARME v2.

One cycle reads attribution kill/scale verdicts, runs research (Crew swarm for
HighLevel missed-call angles, or Dropship Scout), drafts a tracked short-form
post, and queues a single Governance approval. Nothing is posted until an
operator approves. On approve, the post is dispatched through Postiz while
honoring dry-run/live mode and spend guardrails.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

from ..config import Settings
from ..db import Database, utc_now
from ..governance import GovernanceGate
from ..logging_utils import get_logger
from .attribution import AttributionService, sanitize_utm
from .crew import BANNED_PHRASES, FABRICATED_PROOF_PHRASES, TRADE_PAIN_POINTS, TRADE_PROFILES, CrewService
from .dropship import DropshipService
from .media_factory import MediaFactoryService
from .offer import OfferService
from .pin_graphics import (
    PIN_CTA,
    domain_label,
    generate_pin_graphic,
    is_safe_pin_filename,
    pins_dir,
    resolve_pin_path,
)
from .postiz import PostizService
from .pulse import PulseService

log = get_logger("arme_v2.autopilot")

AUTOPILOT_DISPATCH_ACTION = "autopilot_dispatch_post"
DEFAULT_PUBLIC_BASE_URL = "https://18-217-138-45.sslip.io"
ALLOWED_MODES = ("semi_autonomous",)
ALLOWED_FOCUS = ("highlevel", "dropship")
HIGHLEVEL_TRADES = (
    "hvac",
    "plumbing",
    "auto-repair",
    "general-contractor",
    "barbershop",
    "landscaping",
    "cleaning",
    "salon",
    "mobile-mechanic",
)
DROPSHIP_SCOUT_SEED = {
    "title": "Magnetic cable organizer",
    "niche": "desk accessories",
    "supplier_platform": "CJdropshipping",
    "unit_cost_usd": 8.0,
    "shipping_cost_usd": 4.0,
    "sale_price_usd": 49.99,
    "shipping_days": 7,
    "notes": "Autopilot scout seed. Confirm supplier facts before listing.",
}
CYCLE_INTERVAL_SECONDS = 24 * 60 * 60
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class AutopilotError(ValueError):
    """Invalid autopilot input (maps to HTTP 400)."""


def _slugify(value: str, fallback: str = "autopilot") -> str:
    text = _SLUG_RE.sub("-", (value or "").strip().lower()).strip("-")
    return (text or fallback)[:80]


class AutopilotService:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        gate: GovernanceGate,
        crew: CrewService,
        dropship: DropshipService,
        attribution: AttributionService,
        media_factory: MediaFactoryService,
        postiz: PostizService,
        pulse: PulseService,
        offers: OfferService,
    ) -> None:
        self.db = db
        self.settings = settings
        self.gate = gate
        self.crew = crew
        self.dropship = dropship
        self.attribution = attribution
        self.media_factory = media_factory
        self.postiz = postiz
        self.pulse = pulse
        self.offers = offers
        self._task: asyncio.Task[None] | None = None
        self.gate.register_executor(AUTOPILOT_DISPATCH_ACTION, self._execute_dispatch)
        self.ensure_config()

    # ------------------------------------------------------------------ config
    def ensure_config(self) -> dict[str, Any]:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM autopilot_config WHERE id = 1").fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO autopilot_config
                        (id, enabled, mode, focus, public_base_url, daily_posts, updated_at)
                    VALUES (1, 0, 'semi_autonomous', 'highlevel', ?, 1, ?)
                    """,
                    (DEFAULT_PUBLIC_BASE_URL, utc_now()),
                )
                row = conn.execute("SELECT * FROM autopilot_config WHERE id = 1").fetchone()
        return self._config_row(row)

    def get_config(self) -> dict[str, Any]:
        return self.ensure_config()

    def update_config(self, **fields: Any) -> dict[str, Any]:
        current = self.get_config()
        updates: dict[str, Any] = {}
        if "enabled" in fields and fields["enabled"] is not None:
            updates["enabled"] = 1 if bool(fields["enabled"]) else 0
        if fields.get("mode") is not None:
            mode = str(fields["mode"]).strip().lower()
            if mode not in ALLOWED_MODES:
                raise AutopilotError("mode must be 'semi_autonomous'")
            updates["mode"] = mode
        if fields.get("focus") is not None:
            focus = str(fields["focus"]).strip().lower()
            if focus not in ALLOWED_FOCUS:
                raise AutopilotError("focus must be 'highlevel' or 'dropship'")
            updates["focus"] = focus
        if fields.get("public_base_url") is not None:
            url = str(fields["public_base_url"]).strip().rstrip("/")
            if not url.startswith(("http://", "https://")):
                raise AutopilotError("public_base_url must be an absolute http(s) URL")
            updates["public_base_url"] = url[:300]
        if fields.get("daily_posts") is not None:
            try:
                daily = int(fields["daily_posts"])
            except (TypeError, ValueError) as exc:
                raise AutopilotError("daily_posts must be an integer") from exc
            if daily < 1 or daily > 10:
                raise AutopilotError("daily_posts must be between 1 and 10")
            updates["daily_posts"] = daily
        if updates:
            updates["updated_at"] = utc_now()
            sets = ", ".join(f"{k} = ?" for k in updates)
            with self.db.session() as conn:
                conn.execute(
                    f"UPDATE autopilot_config SET {sets} WHERE id = 1",
                    (*updates.values(),),
                )
        return self.get_config() if updates else current

    # ------------------------------------------------------------------ runs
    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM autopilot_runs WHERE id = ?", (run_id,)).fetchone()
        return self._run_row(row) if row else None

    def last_run(self) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute(
                "SELECT * FROM autopilot_runs ORDER BY started_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
        return self._run_row(row) if row else None

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM autopilot_runs ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (max(1, min(int(limit), 100)),),
            ).fetchall()
        return [self._run_row(r) for r in rows]

    def run_cycle(self, focus: str | None = None) -> dict[str, Any]:
        cfg = self.get_config()
        chosen = (focus or cfg["focus"] or "highlevel").strip().lower()
        if chosen not in ALLOWED_FOCUS:
            raise AutopilotError("focus must be 'highlevel' or 'dropship'")

        run_id = f"aprn_{uuid.uuid4().hex[:12]}"
        started = utc_now()
        steps: list[dict[str, Any]] = []
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO autopilot_runs
                    (id, started_at, finished_at, status, focus, summary, steps_json, approval_id)
                VALUES (?, ?, NULL, 'running', ?, '', '[]', NULL)
                """,
                (run_id, started, chosen),
            )

        approval = None
        try:
            if self._posts_today() >= int(cfg["daily_posts"]):
                summary = (
                    f"Daily post cap reached ({cfg['daily_posts']}). "
                    "No new draft was queued."
                )
                steps.append({"step": "daily_cap", "ok": True, "detail": summary})
                self._finish_run(run_id, "skipped", summary, steps, None)
                return {"run": self.get_run(run_id), "approval": None}

            feedback = self._attribution_feedback()
            steps.append({"step": "attribution_feedback", "ok": True, "detail": feedback["plain"]})

            if chosen == "dropship":
                research = self._research_dropship(feedback)
            else:
                research = self._research_highlevel(feedback)
            steps.append(
                {
                    "step": "research",
                    "ok": bool(research.get("citation_passed")),
                    "detail": research.get("plain") or "",
                    "citation_passed": bool(research.get("citation_passed")),
                }
            )
            if not research.get("citation_passed"):
                raise AutopilotError(research.get("plain") or "Citation check failed")

            draft = self._draft_post(cfg, chosen, feedback, research)
            steps.append(
                {
                    "step": "draft_utm",
                    "ok": True,
                    "detail": draft["title"],
                    "tracked_url": draft["tracked_url"],
                    "platform": draft["platform"],
                }
            )

            approval = self.gate.request_approval(
                action_type=AUTOPILOT_DISPATCH_ACTION,
                module="autopilot",
                summary=draft["title"],
                payload={
                    "run_id": run_id,
                    "title": draft["title"],
                    "post_copy": draft["post_copy"],
                    "preview": draft["preview"],
                    "platform": draft["platform"],
                    "tracked_url": draft["tracked_url"],
                    "rationale": draft["rationale"],
                    "campaign_slug": draft["campaign_slug"],
                    "focus": chosen,
                    "pin_filename": draft.get("pin_filename") or "",
                    "pin_media_url": draft.get("pin_media_url") or "",
                    "pin_body": draft.get("pin_body") or "",
                },
                estimated_cost_usd=0.0,
            )
            steps.append(
                {
                    "step": "approval_queue",
                    "ok": True,
                    "detail": f"Queued approval {approval['id']}",
                    "approval_id": approval["id"],
                }
            )
            summary = f"Draft ready for review: {draft['title']}."
            self._finish_run(run_id, "awaiting_approval", summary, steps, approval["id"])
        except Exception as exc:
            summary = f"Autopilot cycle failed: {exc}"
            steps.append({"step": "error", "ok": False, "detail": str(exc)})
            self._finish_run(run_id, "failed", summary, steps, None)
            log.warning("Autopilot cycle failed", extra={"extra_fields": {"run_id": run_id, "error": str(exc)}})
            approval = None

        return {"run": self.get_run(run_id), "approval": approval}

    def decide(self, approval_id: str, decision: str, note: str = "") -> dict[str, Any]:
        item = self.gate.get_approval(approval_id)
        if not item:
            raise KeyError(f"Approval {approval_id} not found")
        if item.get("module") != "autopilot" or item.get("action_type") != AUTOPILOT_DISPATCH_ACTION:
            raise AutopilotError("Approval is not an Autopilot post")
        choice = (decision or "").strip().lower()
        if choice in ("deny", "skip", "reject"):
            approval = self.gate.reject(approval_id, note=note or "Autopilot skip")
            self._mark_run_for_approval(approval_id, "denied", "Operator skipped this post. Nothing was dispatched.")
            return {"approval": approval, "decision": "deny", "dispatch": None}
        if choice != "approve":
            raise AutopilotError("decision must be 'approve' or 'deny'")
        approval = self.gate.approve_and_execute(approval_id, note=note or "Autopilot approve")
        dispatch = approval.get("result") or {}
        status = "dispatched" if approval.get("status") == "executed" else "failed"
        summary = (
            "Approved and dispatched to Postiz."
            if status == "dispatched"
            else f"Approve failed: {dispatch.get('error') or approval.get('status')}"
        )
        self._mark_run_for_approval(approval_id, status, summary)
        return {"approval": approval, "decision": "approve", "dispatch": dispatch}

    # ------------------------------------------------------------------ summary
    def summary(self) -> dict[str, Any]:
        cfg = self.get_config()
        last = self.last_run()
        guardrails = self.pulse.check_guardrails(persist=False)
        pending = self.pending_approvals()
        scoreboard = self.scoreboard()
        health = guardrails.get("status") or "ok"
        alerts = list(guardrails.get("alerts") or [])
        if last and last.get("status") == "failed":
            health = "warning" if health == "ok" else health
            alerts.append(last.get("summary") or "Last Autopilot run failed")
        enabled_label = "On" if cfg["enabled"] else "Off"
        last_plain = "No cycle has run yet."
        if last:
            last_plain = last.get("summary") or last.get("status") or last_plain
        return {
            "config": cfg,
            "status": {
                "enabled": bool(cfg["enabled"]),
                "enabled_label": enabled_label,
                "mode": cfg["mode"],
                "focus": cfg["focus"],
                "health": health,
                "health_line": (
                    "Healthy"
                    if health == "ok" and not alerts
                    else ("; ".join(alerts) if alerts else health)
                ),
                "alerts": alerts,
                "last_run": last,
                "last_run_summary": last_plain,
                "pending_count": len(pending),
                "postiz": self.postiz.status(),
            },
            "pending_approvals": pending,
            "scoreboard": scoreboard,
            "postiz": self.postiz.status(),
        }

    def pending_approvals(self) -> list[dict[str, Any]]:
        items = []
        for approval in self.gate.list_approvals(status_filter="pending", limit=50):
            if approval.get("module") != "autopilot":
                continue
            payload = approval.get("payload") or {}
            items.append(
                {
                    "id": approval["id"],
                    "title": payload.get("title") or approval.get("summary") or "Autopilot post",
                    "preview": payload.get("preview") or payload.get("post_copy") or "",
                    "tracked_url": payload.get("tracked_url") or "",
                    "platform": payload.get("platform") or self.settings.postiz_default_platform or "pinterest",
                    "created_at": approval.get("created_at"),
                    "rationale": payload.get("rationale") or "",
                    "pin_filename": payload.get("pin_filename") or "",
                    "pin_media_url": payload.get("pin_media_url") or "",
                }
            )
        return items

    def scoreboard(self) -> dict[str, Any]:
        attr = self.attribution.summary(days=14)
        totals = attr.get("totals") or {}
        groups = attr.get("groups") or []
        winners = [g for g in groups if g.get("verdict") == "scale"]
        killed = [g for g in groups if g.get("verdict") == "kill"]
        top = winners[0] if winners else (groups[0] if groups else None)
        top_winner = None
        if top:
            campaign = top.get("utm_campaign") or "direct"
            source = top.get("utm_source") or "direct"
            top_winner = f"{campaign} ({source})"
        posts = self.postiz.list_posts(limit=200)
        scheduled = sum(1 for p in posts if p.get("status") in ("scheduled", "dry_run", "approved_dry_run", "pending_approval"))
        campaigns = []
        for g in groups[:8]:
            campaigns.append(
                {
                    "source": g.get("utm_source") or "direct",
                    "campaign": g.get("utm_campaign") or "",
                    "clicks": int(g.get("clicks") or 0),
                    "leads": int(g.get("lead_claims") or 0),
                    "verdict": g.get("verdict") or "keep_testing",
                }
            )
        return {
            "clicks": int(totals.get("clicks") or 0),
            "leads": int(self.offers.count()),
            "scheduled_posts": scheduled,
            "top_winner": top_winner,
            "kill_flags": int(attr.get("kill_count") or 0),
            "kill_campaigns": [
                (g.get("utm_campaign") or g.get("utm_source") or "campaign") for g in killed[:8]
            ],
            "campaigns": campaigns,
        }

    # ------------------------------------------------------------------ background
    def start_background(self) -> None:
        if self._task is not None:
            return
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        if os.environ.get("ARME_TESTING", "").lower() in ("1", "true", "yes"):
            return
        self._task = asyncio.create_task(self._loop())

    async def stop_background(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                cfg = self.get_config()
                if cfg.get("enabled"):
                    await asyncio.to_thread(self.run_cycle)
            except Exception as exc:
                log.error("Autopilot background cycle failed", extra={"extra_fields": {"error": str(exc)}})
            await asyncio.sleep(CYCLE_INTERVAL_SECONDS)

    # ------------------------------------------------------------------ pipeline steps
    def _attribution_feedback(self) -> dict[str, Any]:
        summary = self.attribution.summary(days=14)
        groups = summary.get("groups") or []
        winners = [g for g in groups if g.get("verdict") == "scale"]
        killed = [g for g in groups if g.get("verdict") == "kill"]
        killed_campaigns = {
            sanitize_utm(g.get("utm_campaign") or "") for g in killed if g.get("utm_campaign")
        }
        winner_campaigns = [
            sanitize_utm(g.get("utm_campaign") or "") for g in winners if g.get("utm_campaign")
        ]
        favored_trade = None
        for campaign in winner_campaigns:
            for trade in HIGHLEVEL_TRADES:
                if trade in campaign or trade.replace("-", "") in campaign:
                    favored_trade = trade
                    break
            if favored_trade:
                break
        avoided_trades = []
        for campaign in killed_campaigns:
            for trade in HIGHLEVEL_TRADES:
                if trade in campaign:
                    avoided_trades.append(trade)
        plain_bits = []
        if winners:
            plain_bits.append(
                "Favoring winning campaign "
                + (winners[0].get("utm_campaign") or winners[0].get("utm_source") or "scale")
            )
        else:
            plain_bits.append("No scale winners yet; using the default research angle")
        if killed:
            plain_bits.append(
                "Avoiding killed campaign "
                + (killed[0].get("utm_campaign") or killed[0].get("utm_source") or "kill")
            )
        return {
            "winners": winners,
            "killed": killed,
            "killed_campaigns": sorted(c for c in killed_campaigns if c),
            "winner_campaigns": [c for c in winner_campaigns if c],
            "favored_trade": favored_trade,
            "avoided_trades": avoided_trades,
            "plain": ". ".join(plain_bits) + ".",
            "scale_count": summary.get("scale_count") or 0,
            "kill_count": summary.get("kill_count") or 0,
        }

    def _pick_trade(self, feedback: dict[str, Any]) -> str:
        favored = feedback.get("favored_trade")
        avoided = set(feedback.get("avoided_trades") or [])
        if favored and favored not in avoided:
            return favored
        for trade in HIGHLEVEL_TRADES:
            if trade not in avoided:
                return trade
        return "hvac"

    def _research_highlevel(self, feedback: dict[str, Any]) -> dict[str, Any]:
        trade = self._pick_trade(feedback)
        swarm = self.crew.run_swarm_loop(trade)
        citation = ((swarm.get("red_team") or {}).get("checks") or {}).get("citation_verification") or {}
        citation_passed = bool(citation.get("passed"))
        plan = swarm.get("research_plan") or {}
        guide = swarm.get("guide") or {}
        pain = (TRADE_PAIN_POINTS.get(trade) or [""])[0]
        label = (TRADE_PROFILES.get(trade) or {}).get("label") or trade
        media = self._maybe_compose_shorts(guide.get("slug") or "")
        plain = (
            f"Crew swarm researched {label} missed-call text-back angles"
            + (" and citation check passed." if citation_passed else " but citation check failed.")
        )
        return {
            "kind": "highlevel",
            "trade": trade,
            "label": label,
            "pain": pain,
            "plan_id": swarm.get("research_plan_id") or plan.get("plan_id"),
            "guide_slug": guide.get("slug"),
            "citation_passed": citation_passed,
            "citation_detail": citation.get("detail") or "",
            "media": media,
            "plain": plain,
            "swarm_status": plan.get("status"),
        }

    def _research_dropship(self, feedback: dict[str, Any]) -> dict[str, Any]:
        products = self.dropship.list(limit=50)
        killed = set(feedback.get("killed_campaigns") or [])
        winners = [
            p
            for p in products
            if p.get("verdict") == "winner" and _slugify(p.get("slug") or p.get("title") or "") not in killed
        ]
        product = winners[0] if winners else None
        if product is None:
            product = self.dropship.create(dict(DROPSHIP_SCOUT_SEED))
        product, mode = self.dropship.generate_copy(int(product["id"]))
        citation = self._citation_check_dropship(product)
        hook = ""
        hooks = product.get("ad_hooks") or []
        if hooks and isinstance(hooks, list):
            first = hooks[0] if isinstance(hooks[0], dict) else {}
            hook = str(first.get("hook") or "")
        plain = (
            f"Dropship Scout selected '{product.get('title')}' "
            f"({product.get('verdict')}) and generated copy via {mode}."
        )
        if not citation["passed"]:
            plain += " Citation check failed: " + citation["detail"]
        else:
            plain += " Citation check passed."
        return {
            "kind": "dropship",
            "product": product,
            "generation_mode": mode,
            "hook": hook,
            "citation_passed": citation["passed"],
            "citation_detail": citation["detail"],
            "plain": plain,
        }

    def _citation_check_dropship(self, product: dict[str, Any]) -> dict[str, Any]:
        copy = product.get("product_copy") or {}
        hooks = product.get("ad_hooks") or []
        blob_parts = [
            str(product.get("title") or ""),
            json.dumps(copy, default=str),
            json.dumps(hooks, default=str),
        ]
        text = " ".join(blob_parts).lower()
        issues = []
        if not copy or not hooks:
            issues.append("generated copy or ad hooks missing")
        banned = [p for p in BANNED_PHRASES if p in text]
        if banned:
            issues.append("banned phrases: " + ", ".join(banned[:6]))
        proof = [p for p in FABRICATED_PROOF_PHRASES if p in text]
        if proof:
            issues.append("fabricated proof phrases: " + ", ".join(proof[:6]))
        return {
            "passed": not issues,
            "detail": "Copy is grounded in the scouted product facts" if not issues else "; ".join(issues),
        }

    def _maybe_compose_shorts(self, guide_slug: str) -> dict[str, Any] | None:
        if not guide_slug:
            return None
        guide = self.crew.affiliate.get_guide(guide_slug)
        if not guide or guide.get("status") != "published":
            return {
                "used": False,
                "reason": "guide_not_published",
                "guide_slug": guide_slug,
            }
        try:
            composed = self.media_factory.compose_shorts(
                source_kind="guide",
                source_id=guide_slug,
                affiliate_slug="highlevel",
                utm_source="social",
                utm_medium="organic",
                utm_campaign=_slugify(guide_slug, "highlevel"),
            )
            short = composed.get("short") or composed
            return {
                "used": True,
                "short_id": short.get("id"),
                "title": short.get("title"),
                "script": short.get("script"),
            }
        except Exception as exc:
            return {"used": False, "reason": str(exc), "guide_slug": guide_slug}

    def _draft_post(
        self,
        cfg: dict[str, Any],
        focus: str,
        feedback: dict[str, Any],
        research: dict[str, Any],
    ) -> dict[str, Any]:
        if focus == "dropship":
            product = research.get("product") or {}
            base_slug = _slugify(str(product.get("slug") or product.get("title") or "dropship"), "dropship")
            campaign = self._fresh_campaign(f"dropship-{base_slug}", feedback)
            title = f"Dropship post: {product.get('title') or 'scouted product'}"
            hook = research.get("hook") or f"A practical look at {product.get('title') or 'this product'}."
            rationale = (
                f"{research.get('plain')} Attribution: {feedback.get('plain')} "
                "Queued for operator approval before Postiz dispatch."
            )
            body_core = (
                f"{hook} Check the details and delivery estimate before you order. "
                "This is a draft for operator review."
            )
        else:
            trade = research.get("trade") or "hvac"
            label = research.get("label") or "local businesses"
            pain = research.get("pain") or "Missed calls while staff are busy can send the next customer elsewhere."
            campaign = self._fresh_campaign(f"missed-call-{trade}", feedback)
            title = f"Missed-call text-back for {label}"
            rationale = (
                f"{research.get('plain')} {pain} Attribution: {feedback.get('plain')} "
                "Queued for operator approval before Postiz dispatch."
            )
            media = research.get("media") or {}
            script = (media.get("script") or "").strip() if media.get("used") else ""
            if script:
                body_core = script.split("\n")[0][:280]
            else:
                body_core = (
                    f"{pain} HighLevel can text back missed callers so {label} keep the conversation open. "
                    "Free setup details below. This is a draft for operator review."
                )

        platform = (self.settings.postiz_default_platform or "pinterest").strip().lower() or "pinterest"
        tracked = self._tracked_url(cfg["public_base_url"], campaign, platform=platform)
        post_copy = f"{body_core.strip()}\n{tracked}"
        preview = body_core.strip()[:220]
        pin_filename = self._write_pin_graphic(title=title, body=preview, tracked_url=tracked, campaign=campaign)
        return {
            "title": title,
            "post_copy": post_copy,
            "preview": preview,
            "platform": platform,
            "tracked_url": tracked,
            "rationale": rationale,
            "campaign_slug": campaign,
            "pin_filename": pin_filename,
            "pin_media_url": f"/api/autopilot/media/{pin_filename}" if pin_filename else "",
            "pin_body": preview,
        }

    def _fresh_campaign(self, base: str, feedback: dict[str, Any]) -> str:
        slug = sanitize_utm(base) or "autopilot"
        killed = set(feedback.get("killed_campaigns") or [])
        winners = [c for c in (feedback.get("winner_campaigns") or []) if c and c not in killed]
        if winners:
            preferred = winners[0]
            if preferred not in killed:
                return preferred
        if slug not in killed:
            return slug
        for i in range(2, 12):
            candidate = f"{slug}-{i}"
            if candidate not in killed:
                return candidate
        return f"{slug}-{uuid.uuid4().hex[:6]}"

    def _tracked_url(self, base_url: str, campaign: str, platform: str = "pinterest") -> str:
        root = (base_url or DEFAULT_PUBLIC_BASE_URL).rstrip("/")
        source = "pinterest" if (platform or "pinterest").strip().lower() == "pinterest" else "social"
        query = urlencode(
            {
                "utm_source": source,
                "utm_medium": "organic",
                "utm_campaign": campaign,
            }
        )
        return f"{root}/free-setup?{query}"

    def _write_pin_graphic(self, title: str, body: str, tracked_url: str, campaign: str) -> str:
        filename = f"pin-{_slugify(campaign, 'autopilot')}-{uuid.uuid4().hex[:8]}.png"
        dest = pins_dir(self.settings.data_dir) / filename
        generate_pin_graphic(
            dest,
            title=title,
            body=body,
            cta=PIN_CTA,
            domain=domain_label(tracked_url),
        )
        return filename

    def pin_media_file(self, filename: str):
        return resolve_pin_path(self.settings.data_dir, filename)

    def _execute_dispatch(self, payload: dict[str, Any], approval_id: str) -> dict[str, Any]:
        content = (payload.get("post_copy") or "").strip()
        tracked = (payload.get("tracked_url") or "").strip()
        if tracked and tracked not in content:
            content = (content + "\n" + tracked).strip()
        if not content:
            raise ValueError("post copy is required")
        platform = str(payload.get("platform") or self.settings.postiz_default_platform or "pinterest")
        dry_run = bool(self.settings.postiz_dry_run) or not bool(self.settings.postiz_api_key)
        pin_filename = str(payload.get("pin_filename") or "").strip()
        if not pin_filename or not is_safe_pin_filename(pin_filename):
            pin_filename = self._write_pin_graphic(
                title=str(payload.get("title") or "Autopilot Pin"),
                body=str(payload.get("pin_body") or payload.get("preview") or content),
                tracked_url=tracked,
                campaign=str(payload.get("campaign_slug") or "autopilot"),
            )
        pin_path = resolve_pin_path(self.settings.data_dir, pin_filename)
        if not pin_path.is_file():
            generate_pin_graphic(
                pin_path,
                title=str(payload.get("title") or "Autopilot Pin"),
                body=str(payload.get("pin_body") or payload.get("preview") or content),
                cta=PIN_CTA,
                domain=domain_label(tracked),
            )
        uploaded = self.postiz.upload_media(pin_path)
        media = [{"id": uploaded.get("id"), "path": uploaded.get("path")}]
        title = str(payload.get("title") or "")[:100]
        settings_extra = None
        if platform.strip().lower() == "pinterest":
            settings_extra = {
                "__type": "pinterest",
                "board": (self.settings.postiz_pinterest_board_id or "").strip(),
                "title": title,
                "link": tracked,
                "dominant_color": "#0F172A",
            }
            content = content[:500]
        result = self.postiz.schedule_post(
            content=content,
            platform=platform,
            integration_id=self.settings.postiz_default_integration_id,
            affiliate_slug="",
            utm_source="pinterest" if platform.strip().lower() == "pinterest" else "social",
            utm_medium="organic",
            utm_campaign=str(payload.get("campaign_slug") or "autopilot"),
            dry_run=dry_run,
            bypass_governance=True,
            settings_extra=settings_extra,
            media=media,
            title=title,
            link=tracked,
            board=self.settings.postiz_pinterest_board_id,
        )
        result["approval_id"] = approval_id
        result["tracked_url"] = tracked
        result["pin_filename"] = pin_filename
        result["media"] = media
        return result

    def _posts_today(self) -> int:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self.db.session() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM autopilot_runs
                WHERE started_at LIKE ? AND status IN ('awaiting_approval', 'dispatched')
                """,
                (f"{day}%",),
            ).fetchone()
        return int(row["n"] if row else 0)

    def _finish_run(
        self,
        run_id: str,
        status: str,
        summary: str,
        steps: list[dict[str, Any]],
        approval_id: str | None,
    ) -> None:
        with self.db.session() as conn:
            conn.execute(
                """
                UPDATE autopilot_runs
                SET finished_at = ?, status = ?, summary = ?, steps_json = ?, approval_id = ?
                WHERE id = ?
                """,
                (utc_now(), status, summary, json.dumps(steps, default=str), approval_id, run_id),
            )

    def _mark_run_for_approval(self, approval_id: str, status: str, summary: str) -> None:
        with self.db.session() as conn:
            conn.execute(
                """
                UPDATE autopilot_runs
                SET status = ?, summary = ?, finished_at = COALESCE(finished_at, ?)
                WHERE approval_id = ?
                """,
                (status, summary, utc_now(), approval_id),
            )

    @staticmethod
    def _config_row(row: Any) -> dict[str, Any]:
        return {
            "enabled": bool(row["enabled"]),
            "mode": row["mode"],
            "focus": row["focus"],
            "public_base_url": row["public_base_url"],
            "daily_posts": int(row["daily_posts"]),
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _run_row(row: Any) -> dict[str, Any]:
        item = dict(row)
        try:
            item["steps"] = json.loads(item.pop("steps_json") or "[]")
        except json.JSONDecodeError:
            item["steps"] = []
        return item

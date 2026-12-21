"""FastAPI application entrypoint for ARME v2."""

from __future__ import annotations

import html
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from . import __version__
from .auth import bearer_token_matches, require_auth
from .backup import create_backup
from .cache import CacheService
from .config import Settings, load_settings
from .csv_export import CLICK_CSV_FIELDS, LEAD_CSV_FIELDS, rows_to_csv
from .db import Database
from .governance import GovernanceGate
from .logging_utils import configure_logging, get_logger
from .modules.affiliate import AffiliateLinkError, AffiliateService
from .modules.autopilot import AutopilotError, AutopilotService
from .modules.attribution import (
    AttributionError,
    AttributionService,
    build_tracked_url,
    extract_utm,
)
from .modules.catalogs import CatalogService
from .modules.crew import CrewService
from .modules.demo_agency import DemoAgencyService
from .modules.deposits import DepositService
from .modules.distribution import DistributionService
from .modules.dropship import DropshipError, DropshipService, score_product
from .modules.link_health import LinkHealthService
from .modules.llm import LLMClient
from .modules.local_sweep import LocalSweepService
from .modules.media_factory import MediaFactoryService
from .modules.niche_builder import NicheBuilderService
from .modules.offer import (
    MAX_BODY_BYTES,
    OfferLeadError,
    OfferService,
    confirmation_html,
    error_html,
    honeypot_tripped,
    landing_html,
    parse_json_object,
    parse_urlencoded,
)
from .modules.outreach import OutreachService, verify_unsubscribe_token
from .modules.postiz import PostizService
from .modules.pulse import PulseService
from .modules.queue import QueueGuardrailError, TaskQueueService
from .modules.revenue import RevenueService
from .modules.scheduler import SchedulerGuardrailError, SchedulerService
from .modules.utm_attribution import UtmAttributionService
from .modules.supply_drop import SupplyDropService, WebhookSignatureError
from .modules.telegram import TelegramNotifier
from .modules.toggles import TOGGLEABLE_MODULES, ModuleDisabledError, ModuleToggleService
from .modules.trend_radar import TrendRadarService

log = get_logger("arme_v2.main")
STATIC_DIR = Path(__file__).parent / "static"


# --- Pydantic Request Schemas ---

class ProductInput(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    price_usd: float = Field(..., gt=0)
    supplier: str = ""
    category: str = ""
    description: str = ""
    sku: str | None = None
    external_url: str = ""


class StorefrontBuildRequest(BaseModel):
    niche: str = Field(..., min_length=1, max_length=120)
    title: str = Field(..., min_length=1, max_length=200)
    subtitle: str = ""
    products: list[ProductInput] = Field(default_factory=list)
    publish: bool = False
    catalog_id: int | None = None
    template: str = "store"
    slug: str | None = None


class OrderCreateRequest(BaseModel):
    sku: str = Field(..., min_length=1)
    provider: str | None = None
    dry_run: bool = True
    currency: str = "usd"


class PublicCheckoutRequest(BaseModel):
    sku: str = Field(..., min_length=1)
    provider: str | None = None
    dry_run: bool = True
    currency: str = "usd"


class PayoutRequest(BaseModel):
    amount_usd: float = Field(..., gt=0)
    destination: str = Field(..., min_length=1, max_length=200)
    memo: str = ""


class LocalSweepRequest(BaseModel):
    location: str = Field("Las Vegas, NV", min_length=1)
    keyword: str = Field("appliance repair", min_length=1)
    max_results: int = Field(10, ge=1, le=20)
    targeting_mode: str = Field("all")


class LeadUpdateRequest(BaseModel):
    email: str | None = None
    status: str | None = None
    notes: str | None = None
    phone: str | None = None
    website: str | None = None
    name: str | None = None
    address: str | None = None


class OutreachRecipient(BaseModel):
    to: str = Field(..., min_length=3)
    name: str = ""
    website: str = ""


class OutreachBatchRequest(BaseModel):
    recipients: list[OutreachRecipient] = Field(..., min_length=1)
    dry_run: bool = True
    offer: str = ""


class OutreachFromLeadsRequest(BaseModel):
    lead_ids: list[int] = Field(..., min_length=1)
    dry_run: bool = True
    offer: str = ""


class SuppressionRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)
    reason: str = ""


class ApprovalDecisionRequest(BaseModel):
    note: str = ""


class ClosedLoopRequest(BaseModel):
    niche: str = "appliance-parts"
    title: str = "ARME Verified Parts Store"
    location: str = "Las Vegas, NV"
    keyword: str = "appliance repair"


class AffiliateProgramCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    category: str = ""
    target_trade: str = ""
    signup_url: str = ""
    commission_summary: str = ""
    status: str = "draft"


class AffiliateProgramUpdate(BaseModel):
    name: str | None = None
    category: str | None = None
    target_trade: str | None = None
    signup_url: str | None = None
    commission_summary: str | None = None
    status: str | None = None


class AffiliateLinkCreate(BaseModel):
    slug: str = Field(..., min_length=1, max_length=80)
    program_id: int | None = None
    label: str = ""
    destination_url: str | None = None


class AffiliateLinkUpdate(BaseModel):
    label: str | None = None
    program_id: int | None = None
    destination_url: str | None = None


class CrewGuideRequest(BaseModel):
    trade: str = Field("hvac", min_length=1, max_length=80)
    use_swarm: bool = True


class DropshipProductCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    niche: str = Field("", max_length=120)
    supplier_platform: str = Field("", max_length=80)
    supplier_url: str = Field("", max_length=500)
    slug: str | None = Field(None, max_length=80)
    unit_cost_usd: float = Field(0.0, ge=0)
    shipping_cost_usd: float = Field(0.0, ge=0)
    sale_price_usd: float = Field(..., gt=0)
    payment_fee_pct: float = Field(2.9, ge=0, le=50)
    payment_fee_fixed_usd: float = Field(0.30, ge=0)
    ad_cpa_usd: float = Field(12.0, ge=0)
    return_rate_pct: float = Field(5.0, ge=0, le=100)
    shipping_days: int = Field(7, ge=0, le=365)
    notes: str = Field("", max_length=2000)


class DropshipProductUpdate(BaseModel):
    title: str | None = Field(None, max_length=200)
    niche: str | None = Field(None, max_length=120)
    supplier_platform: str | None = Field(None, max_length=80)
    supplier_url: str | None = Field(None, max_length=500)
    unit_cost_usd: float | None = Field(None, ge=0)
    shipping_cost_usd: float | None = Field(None, ge=0)
    sale_price_usd: float | None = Field(None, gt=0)
    payment_fee_pct: float | None = Field(None, ge=0, le=50)
    payment_fee_fixed_usd: float | None = Field(None, ge=0)
    ad_cpa_usd: float | None = Field(None, ge=0)
    return_rate_pct: float | None = Field(None, ge=0, le=100)
    shipping_days: int | None = Field(None, ge=0, le=365)
    status: str | None = Field(None, max_length=40)
    notes: str | None = Field(None, max_length=2000)


class DropshipScoreRequest(BaseModel):
    unit_cost_usd: float = Field(0.0, ge=0)
    shipping_cost_usd: float = Field(0.0, ge=0)
    sale_price_usd: float = Field(..., gt=0)
    payment_fee_pct: float = Field(2.9, ge=0, le=50)
    payment_fee_fixed_usd: float = Field(0.30, ge=0)
    ad_cpa_usd: float = Field(12.0, ge=0)
    return_rate_pct: float = Field(5.0, ge=0, le=100)
    shipping_days: int = Field(7, ge=0, le=365)


class AttributionLinkRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=300)
    base_url: str | None = Field(None, max_length=300)
    utm_source: str | None = Field(None, max_length=300)
    utm_medium: str | None = Field(None, max_length=300)
    utm_campaign: str | None = Field(None, max_length=300)
    utm_content: str | None = Field(None, max_length=300)
    utm_term: str | None = Field(None, max_length=300)


class AttributionConversionRequest(BaseModel):
    slug: str = Field(..., min_length=1, max_length=200)
    revenue_usd: float = 0.0
    utm_source: str | None = Field(None, max_length=300)
    utm_medium: str | None = Field(None, max_length=300)
    utm_campaign: str | None = Field(None, max_length=300)
    utm_content: str | None = Field(None, max_length=300)
    utm_term: str | None = Field(None, max_length=300)
    notes: str | None = Field(None, max_length=2000)


class BackupRequest(BaseModel):
    keep: int | None = Field(None, ge=1, le=100)


class DemoAgencyRequest(BaseModel):
    lead_ids: list[int] | None = None
    dry_run: bool = True
    max_leads: int = Field(10, ge=1, le=10)


class CatalogCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)


class CatalogCsvRequest(BaseModel):
    csv_text: str = Field(..., min_length=1)
    replace: bool = False


class RevenueEntryRequest(BaseModel):
    amount_usd: float = Field(..., gt=0)
    kind: str = "manual"
    description: str = ""
    affiliate_slug: str = ""
    guide_slug: str = ""
    utm_source: str = ""
    utm_campaign: str = ""
    utm_medium: str = ""
    utm_content: str = ""
    occurred_at: str = ""


class RevenueCsvRequest(BaseModel):
    csv_text: str = Field(..., min_length=1)


class ModuleToggleRequest(BaseModel):
    enabled: bool


class DepositCreateRequest(BaseModel):
    lead_id: int
    amount_usd: float = Field(..., gt=0)
    description: str = ""
    kind: str = "deposit"
    provider: str | None = None
    dry_run: bool = True
    currency: str = "usd"


class GuideUtmRequest(BaseModel):
    utm_source: str = ""
    utm_medium: str = "social"
    utm_campaign: str = ""
    utm_content: str = ""


class SocialDraftRequest(BaseModel):
    platform: str = "generic"
    utm_source: str = ""
    utm_medium: str = "social"
    utm_campaign: str = ""


class CopywriterRequest(BaseModel):
    kind: str = Field(..., min_length=1)
    trade: str = ""
    business_name: str = ""
    location: str = ""
    offer: str = ""


class SchedulerJobCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    job_type: str = Field(..., min_length=1, max_length=80)
    interval_seconds: int = Field(3600, ge=30, le=86400)
    enabled: bool = True
    payload: dict[str, Any] = Field(default_factory=dict)


class SchedulerJobUpdate(BaseModel):
    name: str | None = None
    job_type: str | None = None
    interval_seconds: int | None = Field(None, ge=30, le=86400)
    enabled: bool | None = None
    payload: dict[str, Any] | None = None


class OfferLeadUpdateRequest(BaseModel):
    status: str | None = None
    notes: str | None = None


class AmbientLoopRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    source_path: str = ""
    manifest: dict[str, Any] | None = None
    target_duration_seconds: int = Field(3600, ge=1, le=86400)
    cta_path: str = "/go/jobber"


class MediaExecuteRequest(BaseModel):
    dry_run: bool = True


class ShortsComposeRequest(BaseModel):
    source_kind: str = "guide"
    source_id: str = Field(..., min_length=1, max_length=120)
    affiliate_slug: str = Field(..., min_length=1, max_length=80)
    utm_source: str = "youtube"
    utm_medium: str = "shorts"
    utm_campaign: str = ""
    utm_content: str = ""


class PostizScheduleRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=4000)
    platform: str = "youtube"
    integration_id: str = ""
    affiliate_slug: str = ""
    utm_source: str = ""
    utm_medium: str = "social"
    utm_campaign: str = ""
    utm_content: str = ""
    media_job_id: int | None = None
    dry_run: bool = True
    scheduled_at: str = ""


class UtmCampaignRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    utm_source: str = ""
    utm_medium: str = ""
    utm_campaign: str = ""
    utm_content: str = ""
    affiliate_slug: str = ""
    media_job_id: int | None = None
    postiz_post_id: int | None = None


class QueueJobRequest(BaseModel):
    job_type: str = Field(..., min_length=1, max_length=80)
    payload: dict[str, Any] = Field(default_factory=dict)
    max_attempts: int = Field(3, ge=1, le=8)


class AutopilotConfigRequest(BaseModel):
    enabled: bool | None = None
    mode: str | None = Field(None, max_length=40)
    focus: str | None = Field(None, max_length=40)
    public_base_url: str | None = Field(None, max_length=300)
    daily_posts: int | None = Field(None, ge=1, le=10)


class AutopilotRunRequest(BaseModel):
    focus: str | None = Field(None, max_length=40)


class AutopilotDecideRequest(BaseModel):
    decision: str = Field(..., min_length=1, max_length=20)
    note: str = ""


def _checkout_result_html(title: str, body: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background:#0b1120; color:#f1f5f9;
  max-width: 640px; margin: 3rem auto; padding: 0 1.25rem; line-height: 1.6; }}
a {{ color: #38bdf8; }}
.card {{ background:#19243d; border:1px solid #263554; border-radius: 0.9rem; padding: 1.4rem; }}
</style></head>
<body><div class="card"><h1>{html.escape(title)}</h1>{body}</div></body></html>"""


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or load_settings()
    configure_logging(cfg.log_level)

    db = Database(cfg.db_path)
    gate = GovernanceGate(db, cfg)
    supply_drop = SupplyDropService(db, cfg, gate)
    niche_builder = NicheBuilderService(db, cfg, supply_drop, gate)
    local_sweep = LocalSweepService(db, cfg)
    outreach = OutreachService(db, cfg, gate)
    affiliate = AffiliateService(db)
    offers = OfferService(db)
    llm_client = LLMClient(cfg, gate)
    llm_hook = llm_client.make_strategist_hook() if cfg.llm_api_key else None
    crew = CrewService(
        db,
        affiliate,
        gate,
        llm_hook=llm_hook,
        llm_provider=cfg.resolved_llm_provider if cfg.llm_api_key else "",
        llm_model=cfg.resolved_llm_model if cfg.llm_api_key else "",
        llm_client=llm_client,
    )
    if cfg.llm_api_key:
        crew.copy_hook = llm_client.make_copywriter_hook()
    dropship = DropshipService(db, llm_client)
    attribution = AttributionService(db)
    cache = CacheService(
        redis_url=cfg.redis_url,
        max_items=cfg.cache_max_items,
        default_ttl_seconds=cfg.cache_ttl_seconds,
    )
    queue = TaskQueueService(db, cfg)
    utm_attribution = UtmAttributionService(db)
    catalogs = CatalogService(db)
    revenue = RevenueService(db)
    toggles = ModuleToggleService(db)
    telegram = TelegramNotifier(db, cfg)
    pulse = PulseService(db, cfg, gate, telegram=telegram, revenue=revenue)
    link_health = LinkHealthService(db, cfg, affiliate, telegram=telegram)
    media_factory = MediaFactoryService(
        db,
        cfg,
        affiliate,
        crew,
        niche_builder,
        catalogs,
        llm_hook=llm_client.make_shorts_hook() if cfg.llm_api_key else None,
    )
    postiz = PostizService(db, cfg, gate, utm_attribution)
    pulse.link_health = link_health
    pulse.queue = queue
    pulse.cache = cache
    autopilot = AutopilotService(
        db,
        cfg,
        gate,
        crew,
        dropship,
        attribution,
        media_factory,
        postiz,
        pulse,
        offers,
    )
    demo_agency = DemoAgencyService(
        db, cfg, local_sweep, niche_builder, outreach, crew, toggles, pulse=pulse
    )
    deposits = DepositService(db, supply_drop, local_sweep, revenue)
    distribution = DistributionService(db, cfg, affiliate, niche_builder, crew, gate)
    trend_radar = TrendRadarService(db, crew.cortex)
    scheduler = SchedulerService(db, cfg)
    scheduler.register("trend_radar_scan", lambda _payload: trend_radar.scan())
    scheduler.register("morning_brief_refresh", lambda _payload: pulse.morning_brief(persist=True))
    scheduler.register(
        "draft_pipeline_queue",
        lambda payload: demo_agency.run(
            lead_ids=payload.get("lead_ids"),
            dry_run=True,
            max_leads=int(payload.get("max_leads") or 10),
        ),
    )
    queue.register("link_health_scan", lambda _payload: link_health.scan(notify=True))
    queue.register("morning_brief_refresh", lambda _payload: pulse.morning_brief(persist=True))
    queue.register("utm_performance_refresh", lambda _payload: utm_attribution.performance())
    queue.register(
        "ambient_loop_plan",
        lambda payload: media_factory.create_ambient_loop(
            title=str(payload.get("title") or "Queued ambient loop"),
            source_path=str(payload.get("source_path") or ""),
            manifest=payload.get("manifest"),
            target_duration_seconds=int(payload.get("target_duration_seconds") or 3600),
            description=str(payload.get("description") or ""),
            tags=payload.get("tags") or [],
            cta_path=str(payload.get("cta_path") or "/go/jobber"),
        ),
    )
    queue.register(
        "shorts_compose",
        lambda payload: media_factory.compose_shorts(
            source_kind=str(payload.get("source_kind") or "guide"),
            source_id=str(payload.get("source_id") or ""),
            affiliate_slug=str(payload.get("affiliate_slug") or ""),
            utm_source=str(payload.get("utm_source") or "youtube"),
            utm_medium=str(payload.get("utm_medium") or "shorts"),
            utm_campaign=str(payload.get("utm_campaign") or ""),
            utm_content=str(payload.get("utm_content") or ""),
        ),
    )
    affiliate.seed_starter_programs()

    def _on_approval(approval: dict[str, Any]) -> None:
        telegram.notify(
            "pending_approval",
            f"ARME approval pending: {approval.get('summary') or approval.get('id')}",
        )

    def _on_paid(order: dict[str, Any]) -> None:
        telegram.notify(
            "paid_order",
            f"ARME paid order {order.get('order_id')} for USD {float(order.get('amount_usd') or 0):.2f}",
        )

    gate.add_approval_hook(_on_approval)
    supply_drop.add_paid_hook(_on_paid)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if cfg.token_auto_generated:
            log.warning(
                "ARME_API_TOKEN unset; generated ephemeral dev token for this run",
                extra={"extra_fields": {"token_prefix": cfg.api_token[:6] + "..."}},
            )
        pulse.start_watchdog()
        scheduler.start_background()
        queue.start_background()
        autopilot.start_background()
        log.info("ARME v2 started", extra={"extra_fields": {"version": __version__, "wal": db.journal_mode()}})
        yield
        await autopilot.stop_background()
        await queue.stop_background()
        await scheduler.stop_background()
        await pulse.stop_watchdog()
        log.info("ARME v2 stopped")

    app = FastAPI(
        title="ARME v2",
        version=__version__,
        description="Lean, governed Autonomous Revenue Machine Engine for AWS",
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.db = db
    app.state.gate = gate
    app.state.supply_drop = supply_drop
    app.state.niche_builder = niche_builder
    app.state.local_sweep = local_sweep
    app.state.outreach = outreach
    app.state.pulse = pulse
    app.state.affiliate = affiliate
    app.state.offers = offers
    app.state.crew = crew
    app.state.llm_client = llm_client
    app.state.catalogs = catalogs
    app.state.revenue = revenue
    app.state.toggles = toggles
    app.state.telegram = telegram
    app.state.demo_agency = demo_agency
    app.state.deposits = deposits
    app.state.distribution = distribution
    app.state.trend_radar = trend_radar
    app.state.scheduler = scheduler
    app.state.cache = cache
    app.state.queue = queue
    app.state.attribution = utm_attribution
    app.state.funnel_attribution = attribution
    app.state.link_health = link_health
    app.state.media_factory = media_factory
    app.state.postiz = postiz
    app.state.autopilot = autopilot

    def _ensure_module(name: str) -> None:
        try:
            toggles.require_enabled(name)
        except ModuleDisabledError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.middleware("http")
    async def module_toggle_middleware(request: Request, call_next):
        path = request.url.path
        method = request.method.upper()
        module = None
        if method == "GET" and path.startswith("/go/"):
            module = "affiliate"
        elif method in ("POST", "PATCH", "PUT", "DELETE"):
            if path.startswith("/api/niche-builder") or path.startswith("/api/catalogs"):
                module = "niche_builder"
            elif path.startswith("/api/supply-drop") or path.endswith("/checkout"):
                module = "supply_drop"
            elif path.startswith("/api/local-sweep"):
                module = "local_sweep"
            elif path.startswith("/api/outreach"):
                module = "outreach"
            elif path.startswith("/api/affiliate"):
                module = "affiliate"
            elif path.startswith("/api/crew"):
                module = "crew"
            elif path.startswith("/api/media/shorts"):
                module = "shorts_composer"
            elif path.startswith("/api/media"):
                module = "media_factory"
        if module and module in TOGGLEABLE_MODULES and not toggles.is_enabled(module):
            return JSONResponse(status_code=409, content={"detail": f"Module '{module}' is disabled"})
        return await call_next(request)

    def _draft_access_allowed(request: Request, slug: str, preview_token: str) -> bool:
        if bearer_token_matches(request, cfg.api_token):
            return True
        header_token = request.headers.get("x-preview-token", "")
        if niche_builder.preview_token_matches(slug, preview_token or header_token):
            return True
        return False

    # --- Public Routes (Health + Live Console HTML Shell + published storefronts) ---

    @app.get("/health")
    def health() -> dict[str, Any]:
        guardrails = pulse.check_guardrails(persist=False)
        return {
            "status": guardrails["status"],
            "service": "arme-v2",
            "version": __version__,
            "db_journal_mode": db.journal_mode(),
            "disk_percent": guardrails["disk_percent"],
            "disk_free_gb": guardrails["disk_free_gb"],
            "daily_spend_usd": guardrails["daily_spend_usd"],
            "daily_spend_cap_usd": guardrails["daily_spend_cap_usd"],
            "alerts": guardrails["alerts"],
        }

    @app.get("/", response_class=HTMLResponse)
    @app.get("/console", response_class=HTMLResponse)
    def live_console() -> HTMLResponse:
        html_file = STATIC_DIR / "console.html"
        return HTMLResponse(content=html_file.read_text(encoding="utf-8"), status_code=200)

    @app.get("/storefronts/{slug}/index.html", response_class=HTMLResponse)
    def view_storefront(slug: str, request: Request, preview_token: str = "") -> HTMLResponse:
        sf = niche_builder.get_storefront(slug)
        if not sf:
            raise HTTPException(status_code=404, detail="Storefront not found")
        if sf["status"] != "published" and not _draft_access_allowed(request, slug, preview_token):
            raise HTTPException(
                status_code=401,
                detail="Draft storefronts require operator auth or a valid preview token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        content = niche_builder.read_storefront_html(slug)
        if content is None:
            raise HTTPException(status_code=404, detail="Storefront not found")
        return HTMLResponse(content=content, status_code=200)

    def _create_public_checkout(
        slug: str,
        sku: str,
        provider: str | None,
        dry_run: bool,
        currency: str,
    ) -> dict[str, Any]:
        try:
            niche_builder.public_checkout_allowed(slug, sku)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        try:
            return supply_drop.create_order(
                sku=sku,
                provider=provider,
                dry_run=dry_run,
                currency=currency,
                storefront_slug=slug,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/storefronts/{slug}/checkout")
    async def public_storefront_checkout(slug: str, request: Request) -> Response:
        content_type = (request.headers.get("content-type") or "").lower()
        wants_html = "application/json" not in content_type
        sku = ""
        provider = None
        dry_run = True
        currency = "usd"
        if "application/json" in content_type:
            payload = await request.json()
            req = PublicCheckoutRequest(**payload)
            sku, provider, dry_run, currency = req.sku, req.provider, req.dry_run, req.currency
            wants_html = False
        else:
            form = await request.form()
            sku = str(form.get("sku") or "")
            provider = str(form.get("provider") or "") or None
            dry_run_raw = str(form.get("dry_run") or "true").lower()
            dry_run = dry_run_raw not in ("0", "false", "no")
            currency = str(form.get("currency") or "usd")
            if not sku:
                raise HTTPException(status_code=400, detail="sku is required")

        result = _create_public_checkout(slug, sku, provider, dry_run, currency)
        if not wants_html:
            status_code = 202 if result.get("status") == "approval_required" else 200
            return JSONResponse(content=result, status_code=status_code)
        return _render_checkout_response(result)

    def _render_checkout_response(result: dict[str, Any]) -> HTMLResponse:
        if result.get("status") == "approval_required":
            approval_id = html.escape(str((result.get("approval") or {}).get("id") or ""))
            body = (
                "<p>This live checkout is waiting for operator approval. "
                f"Approval id: <code>{approval_id}</code>.</p>"
                "<p>No payment was created yet.</p>"
            )
            return HTMLResponse(_checkout_result_html("Checkout pending approval", body), status_code=202)
        order_id = html.escape(str(result.get("order_id") or ""))
        checkout_url = html.escape(str(result.get("checkout_url") or ""))
        mode = html.escape(str(result.get("mode") or ""))
        status = html.escape(str(result.get("status") or ""))
        link = f'<p><a href="{checkout_url}">Continue to checkout</a></p>' if checkout_url else ""
        body = (
            f"<p>Order <code>{order_id}</code> created in <strong>{mode}</strong> mode "
            f"({status}).</p>{link}"
        )
        return HTMLResponse(_checkout_result_html("Order request received", body), status_code=200)

    @app.post("/api/storefronts/{slug}/checkout")
    def public_storefront_checkout_api(slug: str, req: PublicCheckoutRequest) -> dict[str, Any]:
        return _create_public_checkout(slug, req.sku, req.provider, req.dry_run, req.currency)

    @app.get("/checkout/success", response_class=HTMLResponse)
    def checkout_success(order_id: str = "") -> HTMLResponse:
        oid = html.escape(order_id)
        body = f"<p>Thanks. If payment completed, order <code>{oid}</code> will be marked paid after the provider webhook is verified.</p>"
        return HTMLResponse(_checkout_result_html("Payment submitted", body))

    @app.get("/checkout/cancel", response_class=HTMLResponse)
    def checkout_cancel(order_id: str = "") -> HTMLResponse:
        oid = html.escape(order_id)
        body = f"<p>Checkout for order <code>{oid}</code> was cancelled. You can return to the storefront and try again.</p>"
        return HTMLResponse(_checkout_result_html("Checkout cancelled", body))

    @app.get("/unsubscribe", response_class=HTMLResponse)
    def unsubscribe(email: str = "", token: str = "") -> HTMLResponse:
        if not verify_unsubscribe_token(cfg.api_token, email, token):
            raise HTTPException(status_code=400, detail="Invalid unsubscribe link")
        outreach.add_suppression(email, reason="recipient unsubscribed", source="unsubscribe")
        body = f"<p><code>{html.escape(email)}</code> has been unsubscribed and will not receive further outreach.</p>"
        return HTMLResponse(_checkout_result_html("Unsubscribed", body))

    # --- Payment webhooks (signature-verified, unauthenticated) ---

    @app.post("/api/webhooks/nowpayments")
    async def nowpayments_webhook(request: Request) -> dict[str, Any]:
        try:
            payload = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="NOWPayments IPN body must be JSON")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="NOWPayments IPN body must be a JSON object")
        signature = request.headers.get("x-nowpayments-sig", "")
        try:
            return supply_drop.handle_nowpayments_ipn(payload, signature)
        except WebhookSignatureError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/webhooks/stripe")
    async def stripe_webhook(request: Request) -> dict[str, Any]:
        raw = await request.body()
        signature = request.headers.get("stripe-signature", "")
        try:
            return supply_drop.handle_stripe_webhook(raw, signature)
        except WebhookSignatureError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # --- Authenticated API Routes ---

    @app.get("/api/overview", dependencies=[Depends(require_auth)])
    def overview() -> dict[str, Any]:
        offer_leads_count = offers.count()
        return {
            "version": __version__,
            "config": cfg.public_summary(),
            "guardrails": pulse.check_guardrails(persist=False),
            "metrics": pulse.metrics_summary(),
            "offer_leads_count": offer_leads_count,
            "dropship_products_count": dropship.summary()["total"],
            "dropship_winners_count": dropship.summary()["winners"],
            **attribution.overview_fields(),
            "modules": {
                "niche_builder": {**niche_builder.status(), "enabled": toggles.is_enabled("niche_builder")},
                "supply_drop": {**supply_drop.status(), "enabled": toggles.is_enabled("supply_drop")},
                "local_sweep": {**local_sweep.status(), "enabled": toggles.is_enabled("local_sweep")},
                "outreach": {**outreach.status(), "enabled": toggles.is_enabled("outreach")},
                "affiliate": {
                    **affiliate.status(),
                    "enabled": toggles.is_enabled("affiliate"),
                    "offer_leads_count": offer_leads_count,
                },
                "crew": {**crew.status(), "enabled": toggles.is_enabled("crew")},
                "dropship": dropship.status(),
                "media_factory": {**media_factory.status(), "enabled": toggles.is_enabled("media_factory")},
                "shorts_composer": {
                    "module": "shorts_composer",
                    "healthy": True,
                    "enabled": toggles.is_enabled("shorts_composer"),
                },
                "postiz": postiz.status(),
                "queue": queue.metrics(),
                "cache": cache.stats(),
            },
            "toggles": toggles.list_toggles(),
        }

    @app.get("/api/guardrails", dependencies=[Depends(require_auth)])
    def guardrails() -> dict[str, Any]:
        return pulse.check_guardrails(persist=True)

    # Niche Builder
    @app.post("/api/niche-builder/build", dependencies=[Depends(require_auth)])
    def build_storefront(req: StorefrontBuildRequest) -> dict[str, Any]:
        try:
            products = [p.model_dump() for p in req.products]
            if req.catalog_id is not None:
                products = catalogs.products_for_storefront(req.catalog_id)
            if not products:
                raise ValueError("Provide products or a catalog_id with at least one item")
            return niche_builder.build_storefront(
                niche=req.niche,
                title=req.title,
                subtitle=req.subtitle,
                products=products,
                publish=req.publish,
                slug=req.slug,
                template=req.template,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/niche-builder/storefronts", dependencies=[Depends(require_auth)])
    def list_storefronts() -> dict[str, Any]:
        return {"storefronts": niche_builder.list_storefronts()}

    @app.post("/api/niche-builder/storefronts/{slug}/preview-token", dependencies=[Depends(require_auth)])
    def rotate_storefront_preview_token(slug: str) -> dict[str, Any]:
        if not niche_builder.get_storefront(slug):
            raise HTTPException(status_code=404, detail="Storefront not found")
        token = niche_builder.rotate_preview_token(slug)
        return {
            "slug": slug,
            "preview_token": token,
            "preview_url": f"/storefronts/{slug}/index.html?preview_token={token}",
        }

    # Supply Drop
    @app.post("/api/supply-drop/products", dependencies=[Depends(require_auth)])
    def add_product(req: ProductInput) -> dict[str, Any]:
        return {"product": supply_drop.register_product(**req.model_dump())}

    @app.get("/api/supply-drop/products", dependencies=[Depends(require_auth)])
    def list_products() -> dict[str, Any]:
        return {"products": supply_drop.list_products()}

    @app.post("/api/supply-drop/orders", dependencies=[Depends(require_auth)])
    def create_order(req: OrderCreateRequest) -> dict[str, Any]:
        try:
            return supply_drop.create_order(
                sku=req.sku,
                provider=req.provider,
                dry_run=req.dry_run,
                currency=req.currency,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/supply-drop/orders", dependencies=[Depends(require_auth)])
    def list_orders() -> dict[str, Any]:
        return {"orders": supply_drop.list_orders()}

    @app.post("/api/supply-drop/deposits", dependencies=[Depends(require_auth)])
    def create_deposit(req: DepositCreateRequest) -> dict[str, Any]:
        try:
            return deposits.create_request(
                lead_id=req.lead_id,
                amount_usd=req.amount_usd,
                description=req.description,
                kind=req.kind,
                provider=req.provider,
                dry_run=req.dry_run,
                currency=req.currency,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/supply-drop/deposits", dependencies=[Depends(require_auth)])
    def list_deposits(lead_id: int | None = None) -> dict[str, Any]:
        return {"deposits": deposits.list_deposits(lead_id=lead_id)}

    @app.post("/api/supply-drop/payouts", dependencies=[Depends(require_auth)])
    def request_payout(req: PayoutRequest) -> dict[str, Any]:
        try:
            return supply_drop.request_payout(req.amount_usd, req.destination, req.memo)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # Local Sweep
    @app.post("/api/local-sweep/run", dependencies=[Depends(require_auth)])
    def run_sweep(req: LocalSweepRequest) -> dict[str, Any]:
        try:
            return local_sweep.sweep(
                location=req.location,
                keyword=req.keyword,
                max_results=req.max_results,
                targeting_mode=req.targeting_mode,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/local-sweep/leads", dependencies=[Depends(require_auth)])
    def list_leads() -> dict[str, Any]:
        return {"leads": deposits.attach_status(local_sweep.list_leads())}

    @app.get("/api/local-sweep/leads.csv", dependencies=[Depends(require_auth)])
    def export_leads_csv() -> Response:
        csv_text = rows_to_csv(local_sweep.list_leads(limit=10000), LEAD_CSV_FIELDS)
        return Response(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="leads.csv"'},
        )

    @app.patch("/api/local-sweep/leads/{lead_id}", dependencies=[Depends(require_auth)])
    def update_lead(lead_id: int, req: LeadUpdateRequest) -> dict[str, Any]:
        try:
            return {"lead": local_sweep.update_lead(lead_id, **req.model_dump())}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # Outreach
    @app.post("/api/outreach/batch", dependencies=[Depends(require_auth)])
    def outreach_batch(req: OutreachBatchRequest) -> dict[str, Any]:
        return outreach.send_batch(
            recipients=[r.model_dump() for r in req.recipients],
            dry_run=req.dry_run,
            offer=req.offer,
        )

    @app.post("/api/outreach/from-leads", dependencies=[Depends(require_auth)])
    def outreach_from_leads(req: OutreachFromLeadsRequest) -> dict[str, Any]:
        leads = local_sweep.get_leads_by_ids(req.lead_ids)
        if not leads:
            raise HTTPException(status_code=404, detail="No matching leads found")
        return outreach.send_from_leads(leads, dry_run=req.dry_run, offer=req.offer)

    @app.get("/api/outreach/logs", dependencies=[Depends(require_auth)])
    def outreach_logs() -> dict[str, Any]:
        return {"logs": outreach.list_logs()}

    @app.get("/api/outreach/suppressions", dependencies=[Depends(require_auth)])
    def list_suppressions() -> dict[str, Any]:
        return {"suppressions": outreach.list_suppressions()}

    @app.post("/api/outreach/suppressions", dependencies=[Depends(require_auth)])
    def add_suppression(req: SuppressionRequest) -> dict[str, Any]:
        try:
            return {"suppression": outreach.add_suppression(req.email, reason=req.reason, source="operator")}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.delete("/api/outreach/suppressions/{email}", dependencies=[Depends(require_auth)])
    def delete_suppression(email: str) -> dict[str, Any]:
        removed = outreach.remove_suppression(email)
        if not removed:
            raise HTTPException(status_code=404, detail="Suppression not found")
        return {"removed": True, "email": email}

    # Governance Approvals
    @app.get("/api/approvals", dependencies=[Depends(require_auth)])
    def list_approvals(status: str | None = None) -> dict[str, Any]:
        return {"approvals": gate.list_approvals(status_filter=status)}

    @app.post("/api/approvals/{approval_id}/approve", dependencies=[Depends(require_auth)])
    def approve_item(approval_id: str, req: ApprovalDecisionRequest) -> dict[str, Any]:
        try:
            return {"approval": gate.approve_and_execute(approval_id, note=req.note)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/approvals/{approval_id}/reject", dependencies=[Depends(require_auth)])
    def reject_item(approval_id: str, req: ApprovalDecisionRequest) -> dict[str, Any]:
        try:
            return {"approval": gate.reject(approval_id, note=req.note)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    # Pulse & Closed-Loop Spine
    @app.post("/api/pipeline/closed-loop", dependencies=[Depends(require_auth)])
    def run_closed_loop(req: ClosedLoopRequest) -> dict[str, Any]:
        """Executes a safe end-to-end dry-run spine cycle and records telemetry in Pulse."""
        for module_name in ("niche_builder", "supply_drop", "local_sweep", "outreach"):
            _ensure_module(module_name)
        sf = niche_builder.build_storefront(
            niche=req.niche,
            title=req.title,
            subtitle="Automated closed-loop storefront smoke test",
            products=[
                {
                    "name": "OEM Replacement Water Filter",
                    "price_usd": 34.95,
                    "supplier": "Verified OEM Catalog",
                    "description": "Direct-fit replacement filter.",
                },
                {
                    "name": "Heavy-Duty Drive Belt Kit",
                    "price_usd": 24.50,
                    "supplier": "Verified OEM Catalog",
                    "description": "Reinforced multi-model belt kit.",
                },
            ],
            publish=False,
        )
        first_sku = sf["products"][0]["sku"]
        order = supply_drop.create_order(sku=first_sku, dry_run=True)
        sweep = local_sweep.sweep(location=req.location, keyword=req.keyword, max_results=4, targeting_mode="all")
        outreach_res = outreach.send_batch(
            recipients=[
                {"to": "demo-lead@example.test", "name": sweep["leads"][0]["name"] if sweep["leads"] else "Local Shop"}
            ],
            dry_run=True,
        )
        metrics = {
            "storefront_slug": sf["storefront"]["slug"],
            "order_id": order["order_id"],
            "leads_saved": sweep["leads_saved"],
            "sweep_mode": sweep["source_mode"],
            "outreach_simulated": outreach_res["processed"],
        }
        run = pulse.record_pipeline_run("closed_loop_dry_run", "completed", metrics)
        return {"run": run, "metrics": metrics}

    @app.get("/api/pulse/runs", dependencies=[Depends(require_auth)])
    def pulse_runs() -> dict[str, Any]:
        return {"runs": pulse.list_runs()}

    @app.get("/api/pulse/metrics", dependencies=[Depends(require_auth)])
    def pulse_metrics() -> dict[str, Any]:
        return {"metrics": pulse.metrics_summary(), "guardrails": pulse.check_guardrails(persist=False)}

    @app.get("/api/pulse/morning-brief", dependencies=[Depends(require_auth)])
    def pulse_morning_brief() -> dict[str, Any]:
        return pulse.morning_brief(persist=True)

    @app.post("/api/pulse/morning-brief/notify", dependencies=[Depends(require_auth)])
    def pulse_morning_brief_notify() -> dict[str, Any]:
        return pulse.notify_morning_brief()

    @app.post("/api/pipeline/demo-agency", dependencies=[Depends(require_auth)])
    def run_demo_agency(req: DemoAgencyRequest) -> dict[str, Any]:
        try:
            return demo_agency.run(lead_ids=req.lead_ids, dry_run=req.dry_run, max_leads=req.max_leads)
        except ModuleDisabledError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/ops/backup", dependencies=[Depends(require_auth)])
    def ops_backup(req: BackupRequest | None = None) -> dict[str, Any]:
        keep = req.keep if req is not None else None
        return create_backup(db, cfg, keep=keep)

    @app.get("/api/ops/backups", dependencies=[Depends(require_auth)])
    def ops_list_backups() -> dict[str, Any]:
        from .backup import list_backups

        files = list_backups(cfg.backups_dir)
        return {
            "backups": [
                {"name": p.name, "bytes": p.stat().st_size, "path": str(p)}
                for p in files
            ]
        }

    # --- Affiliate public routes (tracked redirects + published guides) ---

    @app.get("/go/{slug}")
    def affiliate_go(
        slug: str,
        request: Request,
        utm_source: str = "",
        utm_campaign: str = "",
        utm_medium: str = "",
        utm_content: str = "",
    ) -> RedirectResponse:
        try:
            dest = affiliate.resolve_and_log_click(
                slug,
                referrer=request.headers.get("referer", ""),
                user_agent=request.headers.get("user-agent", ""),
                utm_source=utm_source,
                utm_campaign=utm_campaign,
                utm_medium=utm_medium,
                utm_content=utm_content,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="Affiliate link not found")
        except AffiliateLinkError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        attribution.record_safe(
            "click",
            target_path=f"/go/{slug}",
            slug=slug,
            utm=extract_utm(request.query_params),
            referrer=request.headers.get("referer", ""),
        )
        return RedirectResponse(
            url=dest,
            status_code=302,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    @app.get("/offer/highlevel", response_class=HTMLResponse)
    def highlevel_offer_page(request: Request) -> HTMLResponse:
        utm = extract_utm(request.query_params)
        attribution.record_safe(
            "offer_view",
            target_path="/offer/highlevel",
            slug="highlevel",
            utm=utm,
            referrer=request.headers.get("referer", ""),
        )
        return HTMLResponse(
            content=landing_html(utm),
            status_code=200,
            headers={
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                    "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
                ),
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "strict-origin-when-cross-origin",
            },
        )

    @app.get("/free-setup")
    def free_setup_redirect(request: Request) -> RedirectResponse:
        qs = urlencode([(k, v) for k, v in extract_utm(request.query_params).items()])
        target = "/offer/highlevel" + (f"?{qs}" if qs else "")
        return RedirectResponse(url=target, status_code=302)

    async def _read_capped_body(request: Request) -> bytes:
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > MAX_BODY_BYTES:
                    raise HTTPException(status_code=413, detail="Request body too large")
            except ValueError:
                pass
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Request body too large")
        return body

    @app.post("/offer/highlevel/claim")
    async def claim_highlevel_offer(request: Request) -> Response:
        content_type = (request.headers.get("content-type") or "").lower()
        wants_html = "application/json" not in content_type
        body = await _read_capped_body(request)
        try:
            if "application/json" in content_type:
                payload = parse_json_object(body)
                wants_html = False
            else:
                payload = parse_urlencoded(body)
        except json.JSONDecodeError:
            if wants_html:
                return HTMLResponse(error_html("The request body was not valid JSON."), status_code=400)
            raise HTTPException(status_code=400, detail="Malformed JSON")

        if honeypot_tripped(payload):
            if wants_html:
                return HTMLResponse(confirmation_html(), status_code=201)
            return JSONResponse(content={"ok": True, "dropped": True}, status_code=201)

        try:
            lead = offers.create_lead(payload)
        except OfferLeadError as exc:
            if wants_html:
                return HTMLResponse(error_html(str(exc)), status_code=422)
            raise HTTPException(status_code=422, detail=str(exc))

        claim_utm = extract_utm(payload) or extract_utm(request.query_params)
        attribution.record_safe(
            "lead_claim",
            target_path="/offer/highlevel/claim",
            slug="highlevel",
            utm=claim_utm,
            referrer=request.headers.get("referer", ""),
            notes=f"offer_lead_id={lead['id']}",
        )

        if wants_html:
            return HTMLResponse(confirmation_html(), status_code=201)
        return JSONResponse(content={"ok": True, "lead": lead}, status_code=201)

    @app.get("/guides", response_class=HTMLResponse)
    def guides_index() -> HTMLResponse:
        return HTMLResponse(content=distribution.guides_index_html(), status_code=200)

    @app.get("/sitemap.xml")
    def sitemap() -> Response:
        return Response(content=distribution.sitemap_xml(), media_type="application/xml; charset=utf-8")

    @app.get("/guides/{slug}", response_class=HTMLResponse)
    def affiliate_guide(slug: str) -> HTMLResponse:
        content = affiliate.get_published_guide_html(slug)
        if content is None:
            raise HTTPException(status_code=404, detail="Guide not found")
        return HTMLResponse(
            content=content,
            status_code=200,
            headers={
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; base-uri 'none'; form-action 'none'",
                "X-Content-Type-Options": "nosniff",
            },
        )

    # --- Affiliate authenticated API ---

    @app.post("/api/affiliate/seed", dependencies=[Depends(require_auth)])
    def affiliate_seed() -> dict[str, Any]:
        return affiliate.seed_starter_programs()

    @app.get("/api/affiliate/programs", dependencies=[Depends(require_auth)])
    def affiliate_programs() -> dict[str, Any]:
        return {"programs": affiliate.list_programs()}

    @app.post("/api/affiliate/programs", dependencies=[Depends(require_auth)])
    def affiliate_create_program(req: AffiliateProgramCreate) -> dict[str, Any]:
        try:
            return {"program": affiliate.create_program(**req.model_dump())}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.patch("/api/affiliate/programs/{program_id}", dependencies=[Depends(require_auth)])
    def affiliate_update_program(program_id: int, req: AffiliateProgramUpdate) -> dict[str, Any]:
        try:
            return {"program": affiliate.update_program(program_id, **req.model_dump())}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/affiliate/links", dependencies=[Depends(require_auth)])
    def affiliate_links() -> dict[str, Any]:
        return {"links": affiliate.list_links()}

    @app.post("/api/affiliate/links", dependencies=[Depends(require_auth)])
    def affiliate_create_link(req: AffiliateLinkCreate) -> dict[str, Any]:
        try:
            return {"link": affiliate.create_link(**req.model_dump())}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.patch("/api/affiliate/links/{slug}", dependencies=[Depends(require_auth)])
    def affiliate_update_link(slug: str, req: AffiliateLinkUpdate) -> dict[str, Any]:
        try:
            return {"link": affiliate.update_link(slug, **req.model_dump())}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/affiliate/analytics", dependencies=[Depends(require_auth)])
    def affiliate_analytics() -> dict[str, Any]:
        return affiliate.analytics_summary()

    @app.get("/api/affiliate/offer-leads", dependencies=[Depends(require_auth)])
    def list_offer_leads() -> dict[str, Any]:
        return offers.list_leads()

    @app.patch("/api/affiliate/offer-leads/{lead_id}", dependencies=[Depends(require_auth)])
    def update_offer_lead(lead_id: int, req: OfferLeadUpdateRequest) -> dict[str, Any]:
        try:
            return {"lead": offers.update_lead(lead_id, status=req.status, notes=req.notes)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except OfferLeadError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/affiliate/clicks.csv", dependencies=[Depends(require_auth)])
    def export_affiliate_clicks_csv() -> Response:
        csv_text = rows_to_csv(affiliate.list_clicks(), CLICK_CSV_FIELDS)
        return Response(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="affiliate-clicks.csv"'},
        )

    @app.get("/api/affiliate/guides", dependencies=[Depends(require_auth)])
    def affiliate_guides() -> dict[str, Any]:
        return {"guides": affiliate.list_guides()}

    @app.get("/api/affiliate/guides/{slug}", dependencies=[Depends(require_auth)])
    def affiliate_guide_detail(slug: str) -> dict[str, Any]:
        guide = affiliate.get_guide(slug)
        if not guide:
            raise HTTPException(status_code=404, detail="Guide not found")
        return {"guide": guide}

    @app.post("/api/affiliate/guides/{slug}/utm", dependencies=[Depends(require_auth)])
    def affiliate_guide_utm(slug: str, req: GuideUtmRequest) -> dict[str, Any]:
        try:
            return distribution.build_guide_utm(
                slug,
                utm_source=req.utm_source,
                utm_medium=req.utm_medium,
                utm_campaign=req.utm_campaign,
                utm_content=req.utm_content,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/affiliate/guides/{slug}/social-draft", dependencies=[Depends(require_auth)])
    def affiliate_social_draft(slug: str, req: SocialDraftRequest) -> dict[str, Any]:
        try:
            return distribution.create_social_draft(
                slug,
                platform=req.platform,
                utm_source=req.utm_source,
                utm_medium=req.utm_medium,
                utm_campaign=req.utm_campaign,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.get("/api/affiliate/social-drafts", dependencies=[Depends(require_auth)])
    def affiliate_social_drafts() -> dict[str, Any]:
        return {"drafts": distribution.list_drafts()}

    # --- Virtual-Company Crew (Cortex, Strategist, Red Team, Governance) ---

    @app.post("/api/crew/strategist/generate", dependencies=[Depends(require_auth)])
    def crew_strategist(req: CrewGuideRequest) -> dict[str, Any]:
        try:
            return crew.strategist_generate(req.trade)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/crew/red-team/{slug}", dependencies=[Depends(require_auth)])
    def crew_red_team(slug: str) -> dict[str, Any]:
        try:
            return crew.red_team_audit(slug)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/crew/guides/{slug}/submit", dependencies=[Depends(require_auth)])
    def crew_submit(slug: str) -> dict[str, Any]:
        try:
            return crew.submit_for_approval(slug)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/crew/run", dependencies=[Depends(require_auth)])
    def crew_run(req: CrewGuideRequest) -> dict[str, Any]:
        try:
            # use_swarm defaults to true. Legacy callers that omit the flag keep the original
            # single-Strategist loop only when an LLM is configured, because the existing LLM
            # tests assert exactly one provider call per run; with no LLM configured the swarm
            # (template workers) is the default.
            if "use_swarm" in req.model_fields_set:
                use_swarm = req.use_swarm
            else:
                use_swarm = not bool(getattr(llm_client, "configured", False))
            return crew.run_loop(req.trade, use_swarm=use_swarm)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/crew/plans", dependencies=[Depends(require_auth)])
    def crew_plans(limit: int = 50) -> dict[str, Any]:
        plans = crew.list_research_plans(limit=limit)
        return {"count": crew.research_plans_count(), "returned": len(plans), "plans": plans}

    @app.get("/api/crew/plans/{plan_id}", dependencies=[Depends(require_auth)])
    def crew_plan_detail(plan_id: str) -> dict[str, Any]:
        plan = crew.get_research_plan(plan_id)
        if not plan:
            raise HTTPException(status_code=404, detail="Research plan not found")
        plan["workers"] = [
            {
                "role": a["worker_role"],
                "artifact_id": a["id"],
                "file_path": a["file_path"],
                "summary_line": a["summary_line"],
                "generation_mode": a["generation_mode"],
                "claim_count": a["claim_count"],
                "sha256": a["sha256"],
            }
            for a in plan["artifacts"]
        ]
        return {"plan": plan}

    @app.get("/api/crew/cortex", dependencies=[Depends(require_auth)])
    def crew_cortex(role: str | None = None, topic: str | None = None, limit: int = 50) -> dict[str, Any]:
        return {"entries": crew.cortex.recall(role=role, topic=topic, limit=max(1, min(limit, 200)))}

    @app.post("/api/crew/copywriter", dependencies=[Depends(require_auth)])
    def crew_copywriter(req: CopywriterRequest) -> dict[str, Any]:
        try:
            return crew.generate_copy(
                kind=req.kind,
                trade=req.trade,
                business_name=req.business_name,
                location=req.location,
                offer=req.offer,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/trend-radar", dependencies=[Depends(require_auth)])
    def trend_radar_latest() -> dict[str, Any]:
        return trend_radar.latest_insights()

    @app.post("/api/trend-radar/scan", dependencies=[Depends(require_auth)])
    def trend_radar_scan() -> dict[str, Any]:
        return trend_radar.scan()

    @app.get("/api/scheduler/jobs", dependencies=[Depends(require_auth)])
    def scheduler_jobs() -> dict[str, Any]:
        return {"jobs": scheduler.list_jobs(), "safe_job_types": ["trend_radar_scan", "morning_brief_refresh", "draft_pipeline_queue"]}

    @app.post("/api/scheduler/jobs", dependencies=[Depends(require_auth)])
    def scheduler_create_job(req: SchedulerJobCreate) -> dict[str, Any]:
        try:
            return {"job": scheduler.create_job(**req.model_dump())}
        except (SchedulerGuardrailError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.patch("/api/scheduler/jobs/{job_id}", dependencies=[Depends(require_auth)])
    def scheduler_update_job(job_id: int, req: SchedulerJobUpdate) -> dict[str, Any]:
        try:
            return {"job": scheduler.update_job(job_id, **req.model_dump())}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except (SchedulerGuardrailError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/scheduler/runs", dependencies=[Depends(require_auth)])
    def scheduler_runs() -> dict[str, Any]:
        return {"runs": scheduler.list_runs()}

    @app.post("/api/scheduler/tick", dependencies=[Depends(require_auth)])
    def scheduler_tick() -> dict[str, Any]:
        return scheduler.tick(force=False)

    # --- Catalogs ---

    @app.get("/api/catalogs", dependencies=[Depends(require_auth)])
    def list_catalogs() -> dict[str, Any]:
        return {"catalogs": catalogs.list_catalogs()}

    @app.post("/api/catalogs", dependencies=[Depends(require_auth)])
    def create_catalog(req: CatalogCreateRequest) -> dict[str, Any]:
        try:
            return {"catalog": catalogs.create_catalog(req.name)}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/catalogs/{catalog_id}", dependencies=[Depends(require_auth)])
    def get_catalog(catalog_id: int) -> dict[str, Any]:
        catalog = catalogs.get_catalog(catalog_id)
        if not catalog:
            raise HTTPException(status_code=404, detail="Catalog not found")
        return {"catalog": catalog, "items": catalogs.list_items(catalog_id)}

    async def _read_csv_payload(request: Request) -> tuple[str, bool]:
        content_type = (request.headers.get("content-type") or "").lower()
        if "application/json" in content_type:
            payload = await request.json()
            return str(payload.get("csv_text") or ""), bool(payload.get("replace") or False)
        if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
            form = await request.form()
            upload = form.get("file")
            text = str(form.get("csv_text") or "")
            if upload is not None and hasattr(upload, "read"):
                raw = await upload.read()
                text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
            replace_raw = str(form.get("replace") or "").lower()
            return text, replace_raw in ("1", "true", "yes", "on")
        body = (await request.body()).decode("utf-8")
        return body, False

    @app.post("/api/catalogs/{catalog_id}/import", dependencies=[Depends(require_auth)])
    async def import_catalog_csv(catalog_id: int, request: Request) -> dict[str, Any]:
        text, replace_flag = await _read_csv_payload(request)
        try:
            return catalogs.import_csv(catalog_id, text, replace=replace_flag)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # --- Revenue ---

    @app.get("/api/revenue/entries", dependencies=[Depends(require_auth)])
    def list_revenue() -> dict[str, Any]:
        return {"entries": revenue.list_entries(), "summary": revenue.summary()}

    @app.post("/api/revenue/entries", dependencies=[Depends(require_auth)])
    def create_revenue(req: RevenueEntryRequest) -> dict[str, Any]:
        try:
            return {"entry": revenue.log_entry(**req.model_dump()), "summary": revenue.summary()}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/revenue/import", dependencies=[Depends(require_auth)])
    async def import_revenue_csv(request: Request) -> dict[str, Any]:
        text, _replace = await _read_csv_payload(request)
        try:
            return revenue.import_csv(text)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/revenue/summary", dependencies=[Depends(require_auth)])
    def revenue_summary() -> dict[str, Any]:
        return revenue.summary()

    # --- Module toggles ---

    @app.get("/api/modules", dependencies=[Depends(require_auth)])
    def list_modules() -> dict[str, Any]:
        return {"modules": toggles.list_toggles()}

    @app.patch("/api/modules/{module}", dependencies=[Depends(require_auth)])
    def update_module(module: str, req: ModuleToggleRequest) -> dict[str, Any]:
        try:
            return {"module": toggles.set_enabled(module, req.enabled)}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/telegram/alerts", dependencies=[Depends(require_auth)])
    def telegram_alerts() -> dict[str, Any]:
        return {
            "configured": telegram.configured,
            "dry_run": cfg.telegram_dry_run,
            "alerts": telegram.list_alerts(),
        }

    def _dropship_422(exc: DropshipError) -> HTTPException:
        return HTTPException(status_code=422, detail={"message": "Invalid dropship input", "errors": exc.errors})

    @app.get("/api/dropship/products", dependencies=[Depends(require_auth)])
    def dropship_list(limit: int = 500) -> dict[str, Any]:
        products = dropship.list(limit=limit)
        return {"products": products, "summary": dropship.summary()}

    @app.post("/api/dropship/products", status_code=201, dependencies=[Depends(require_auth)])
    def dropship_create(req: DropshipProductCreate) -> dict[str, Any]:
        try:
            return {"product": dropship.create(req.model_dump())}
        except DropshipError as exc:
            raise _dropship_422(exc)

    @app.post("/api/dropship/score", dependencies=[Depends(require_auth)])
    def dropship_score(req: DropshipScoreRequest) -> dict[str, Any]:
        try:
            return {"score": score_product(req.model_dump()), "saved": False}
        except DropshipError as exc:
            raise _dropship_422(exc)

    @app.get("/api/dropship/products/{product_id}", dependencies=[Depends(require_auth)])
    def dropship_get(product_id: int) -> dict[str, Any]:
        product = dropship.get(product_id)
        if product is None:
            raise HTTPException(status_code=404, detail="Dropship product not found")
        return {"product": product}

    @app.patch("/api/dropship/products/{product_id}", dependencies=[Depends(require_auth)])
    def dropship_update(product_id: int, req: DropshipProductUpdate) -> dict[str, Any]:
        try:
            return {"product": dropship.update(product_id, req.model_dump(exclude_unset=True))}
        except KeyError:
            raise HTTPException(status_code=404, detail="Dropship product not found")
        except DropshipError as exc:
            raise _dropship_422(exc)

    @app.post("/api/dropship/products/{product_id}/generate-copy", dependencies=[Depends(require_auth)])
    def dropship_generate_copy(product_id: int) -> dict[str, Any]:
        try:
            product, mode = dropship.generate_copy(product_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="Dropship product not found")
        return {
            "product": product,
            "generation_mode": mode,
            "product_copy": product["product_copy"],
            "ad_hooks": product["ad_hooks"],
        }

    @app.post("/api/attribution/link", dependencies=[Depends(require_auth)])
    def attribution_link(req: AttributionLinkRequest, request: Request) -> dict[str, Any]:
        try:
            return build_tracked_url(
                base_url=req.base_url,
                path=req.path,
                utm=req.model_dump(),
                default_base=str(request.base_url).rstrip("/"),
            )
        except AttributionError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    @app.post("/api/attribution/conversions", status_code=201, dependencies=[Depends(require_auth)])
    def attribution_conversion(req: AttributionConversionRequest) -> dict[str, Any]:
        try:
            return {"conversion": attribution.record_conversion(req.model_dump())}
        except AttributionError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    @app.get("/api/attribution/summary", dependencies=[Depends(require_auth)])
    def attribution_summary(days: int = 14) -> dict[str, Any]:
        return attribution.summary(days=days)

    @app.get("/api/attribution/events", dependencies=[Depends(require_auth)])
    def attribution_events(limit: int = 50, event_type: str | None = None) -> dict[str, Any]:
        limit = max(1, min(int(limit), 500))
        with db.session() as conn:
            if event_type:
                rows = conn.execute(
                    "SELECT * FROM utm_events WHERE event_type = ? ORDER BY id DESC LIMIT ?", (event_type, limit)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM utm_events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return {"count": attribution.count(), "events": [dict(r) for r in rows]}
    # --- Module 9: ambient loops + shorts composer ---

    @app.post("/api/media/ambient-loops", dependencies=[Depends(require_auth)])
    def create_ambient_loop(req: AmbientLoopRequest) -> dict[str, Any]:
        try:
            return media_factory.create_ambient_loop(**req.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/media/jobs", dependencies=[Depends(require_auth)])
    def list_media_jobs(kind: str | None = None) -> dict[str, Any]:
        return {"jobs": media_factory.list_jobs(kind=kind)}

    @app.get("/api/media/jobs/{job_id}", dependencies=[Depends(require_auth)])
    def get_media_job(job_id: int) -> dict[str, Any]:
        job = media_factory.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Media job not found")
        return {"job": job}

    @app.post("/api/media/jobs/{job_id}/execute", dependencies=[Depends(require_auth)])
    def execute_media_job(job_id: int, req: MediaExecuteRequest) -> dict[str, Any]:
        try:
            return media_factory.execute_job(job_id, dry_run=req.dry_run)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/media/shorts/compose", dependencies=[Depends(require_auth)])
    def compose_shorts(req: ShortsComposeRequest) -> dict[str, Any]:
        try:
            return media_factory.compose_shorts(**req.model_dump())
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/media/shorts", dependencies=[Depends(require_auth)])
    def list_shorts() -> dict[str, Any]:
        return {"shorts": media_factory.list_shorts()}

    # --- Link conversion health ---

    @app.post("/api/links/health/scan", dependencies=[Depends(require_auth)])
    def scan_link_health() -> dict[str, Any]:
        return link_health.scan(notify=True)

    @app.get("/api/links/health", dependencies=[Depends(require_auth)])
    def latest_link_health() -> dict[str, Any]:
        return link_health.latest()

    @app.get("/api/links/health/conversion", dependencies=[Depends(require_auth)])
    def link_conversion_health() -> dict[str, Any]:
        return link_health.conversion_health()

    # --- Postiz + closed-loop UTM ---

    @app.post("/api/postiz/schedule", dependencies=[Depends(require_auth)])
    def postiz_schedule(req: PostizScheduleRequest) -> dict[str, Any]:
        try:
            return postiz.schedule_post(**req.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/postiz/posts", dependencies=[Depends(require_auth)])
    def postiz_posts() -> dict[str, Any]:
        return {"posts": postiz.list_posts(), "status": postiz.status()}

    @app.post("/api/utm/campaigns", dependencies=[Depends(require_auth)])
    def create_utm_campaign(req: UtmCampaignRequest) -> dict[str, Any]:
        try:
            return {"campaign": utm_attribution.create_campaign(**req.model_dump())}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/utm/campaigns", dependencies=[Depends(require_auth)])
    def list_utm_campaigns() -> dict[str, Any]:
        return {"campaigns": utm_attribution.list_campaigns()}

    @app.get("/api/utm/campaigns/performance", dependencies=[Depends(require_auth)])
    def utm_campaign_performance() -> dict[str, Any]:
        return utm_attribution.performance()

    @app.get("/api/utm/campaigns/{campaign_id}/performance", dependencies=[Depends(require_auth)])
    def utm_campaign_performance_detail(campaign_id: int) -> dict[str, Any]:
        try:
            return utm_attribution.performance(campaign_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    # --- Async queue + cache ---

    @app.post("/api/queue/jobs", dependencies=[Depends(require_auth)])
    def enqueue_job(req: QueueJobRequest) -> dict[str, Any]:
        try:
            return {"job": queue.enqueue(req.job_type, req.payload, max_attempts=req.max_attempts)}
        except (QueueGuardrailError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/queue/jobs", dependencies=[Depends(require_auth)])
    def list_queue_jobs() -> dict[str, Any]:
        return {"jobs": queue.list_jobs(), "metrics": queue.metrics()}

    @app.get("/api/queue/metrics", dependencies=[Depends(require_auth)])
    def queue_metrics() -> dict[str, Any]:
        return queue.metrics()

    @app.post("/api/queue/tick", dependencies=[Depends(require_auth)])
    def queue_tick() -> dict[str, Any]:
        return queue.process_available()

    @app.get("/api/cache/stats", dependencies=[Depends(require_auth)])
    def cache_stats() -> dict[str, Any]:
        return cache.stats()

    # --- Autopilot ---

    @app.get("/api/autopilot/summary", dependencies=[Depends(require_auth)])
    def autopilot_summary() -> dict[str, Any]:
        return autopilot.summary()

    @app.post("/api/autopilot/config", dependencies=[Depends(require_auth)])
    def autopilot_config(req: AutopilotConfigRequest) -> dict[str, Any]:
        try:
            return {"config": autopilot.update_config(**req.model_dump())}
        except AutopilotError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/autopilot/run", dependencies=[Depends(require_auth)])
    def autopilot_run(req: AutopilotRunRequest | None = None) -> dict[str, Any]:
        try:
            focus = req.focus if req is not None else None
            return autopilot.run_cycle(focus=focus)
        except AutopilotError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/autopilot/approvals/{approval_id}/decide", dependencies=[Depends(require_auth)])
    def autopilot_decide(approval_id: str, req: AutopilotDecideRequest) -> dict[str, Any]:
        try:
            return autopilot.decide(approval_id, req.decision, note=req.note)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except AutopilotError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.get("/api/autopilot/media/{filename}", dependencies=[Depends(require_auth)])
    def autopilot_pin_media(filename: str) -> FileResponse:
        try:
            path = autopilot.pin_media_file(filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Pin graphic not found")
        return FileResponse(path, media_type="image/png", filename=path.name)

    return app


app = create_app()

"""FastAPI application entrypoint for ARME v2."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import __version__
from .auth import require_auth
from .config import Settings, load_settings
from .db import Database
from .governance import GovernanceGate
from .logging_utils import configure_logging, get_logger
from .modules.local_sweep import LocalSweepService
from .modules.niche_builder import NicheBuilderService
from .modules.outreach import OutreachService
from .modules.affiliate import AffiliateLinkError, AffiliateService
from .modules.crew import CrewService
from .modules.llm import LLMClient
from .modules.pulse import PulseService
from .modules.supply_drop import SupplyDropService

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


class StorefrontBuildRequest(BaseModel):
    niche: str = Field(..., min_length=1, max_length=120)
    title: str = Field(..., min_length=1, max_length=200)
    subtitle: str = ""
    products: list[ProductInput] = Field(..., min_length=1)
    publish: bool = False


class OrderCreateRequest(BaseModel):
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


class OutreachRecipient(BaseModel):
    to: str = Field(..., min_length=3)
    name: str = ""
    website: str = ""


class OutreachBatchRequest(BaseModel):
    recipients: list[OutreachRecipient] = Field(..., min_length=1)
    dry_run: bool = True
    offer: str = ""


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


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or load_settings()
    configure_logging(cfg.log_level)

    db = Database(cfg.db_path)
    gate = GovernanceGate(db, cfg)
    supply_drop = SupplyDropService(db, cfg, gate)
    niche_builder = NicheBuilderService(db, cfg, supply_drop, gate)
    local_sweep = LocalSweepService(db, cfg)
    outreach = OutreachService(db, cfg, gate)
    pulse = PulseService(db, cfg, gate)
    affiliate = AffiliateService(db)
    llm_client = LLMClient(cfg, gate)
    llm_hook = llm_client.make_strategist_hook() if cfg.llm_api_key else None
    crew = CrewService(
        db,
        affiliate,
        gate,
        llm_hook=llm_hook,
        llm_provider=cfg.resolved_llm_provider if cfg.llm_api_key else "",
        llm_model=cfg.resolved_llm_model if cfg.llm_api_key else "",
    )
    affiliate.seed_starter_programs()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if cfg.token_auto_generated:
            log.warning(
                "ARME_API_TOKEN unset; generated ephemeral dev token for this run",
                extra={"extra_fields": {"token_prefix": cfg.api_token[:6] + "..."}},
            )
        pulse.start_watchdog()
        log.info("ARME v2 started", extra={"extra_fields": {"version": __version__, "wal": db.journal_mode()}})
        yield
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
    app.state.crew = crew
    app.state.llm_client = llm_client

    # --- Public Routes (Health + Live Console HTML Shell + Storefront Previews) ---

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
    def view_storefront(slug: str) -> HTMLResponse:
        content = niche_builder.read_storefront_html(slug)
        if content is None:
            raise HTTPException(status_code=404, detail="Storefront not found")
        return HTMLResponse(content=content, status_code=200)

    # --- Authenticated API Routes ---

    @app.get("/api/overview", dependencies=[Depends(require_auth)])
    def overview() -> dict[str, Any]:
        return {
            "version": __version__,
            "config": cfg.public_summary(),
            "guardrails": pulse.check_guardrails(persist=False),
            "metrics": pulse.metrics_summary(),
            "modules": {
                "niche_builder": niche_builder.status(),
                "supply_drop": supply_drop.status(),
                "local_sweep": local_sweep.status(),
                "outreach": outreach.status(),
                "affiliate": affiliate.status(),
                "crew": crew.status(),
            },
        }

    @app.get("/api/guardrails", dependencies=[Depends(require_auth)])
    def guardrails() -> dict[str, Any]:
        return pulse.check_guardrails(persist=True)

    # Niche Builder
    @app.post("/api/niche-builder/build", dependencies=[Depends(require_auth)])
    def build_storefront(req: StorefrontBuildRequest) -> dict[str, Any]:
        try:
            return niche_builder.build_storefront(
                niche=req.niche,
                title=req.title,
                subtitle=req.subtitle,
                products=[p.model_dump() for p in req.products],
                publish=req.publish,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/niche-builder/storefronts", dependencies=[Depends(require_auth)])
    def list_storefronts() -> dict[str, Any]:
        return {"storefronts": niche_builder.list_storefronts()}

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
        return {"leads": local_sweep.list_leads()}

    # Outreach
    @app.post("/api/outreach/batch", dependencies=[Depends(require_auth)])
    def outreach_batch(req: OutreachBatchRequest) -> dict[str, Any]:
        return outreach.send_batch(
            recipients=[r.model_dump() for r in req.recipients],
            dry_run=req.dry_run,
            offer=req.offer,
        )

    @app.get("/api/outreach/logs", dependencies=[Depends(require_auth)])
    def outreach_logs() -> dict[str, Any]:
        return {"logs": outreach.list_logs()}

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


    # --- Affiliate public routes (tracked redirects + published guides) ---

    @app.get("/go/{slug}")
    def affiliate_go(
        slug: str,
        request: Request,
        utm_source: str = "",
        utm_campaign: str = "",
    ) -> RedirectResponse:
        try:
            dest = affiliate.resolve_and_log_click(
                slug,
                referrer=request.headers.get("referer", ""),
                user_agent=request.headers.get("user-agent", ""),
                utm_source=utm_source,
                utm_campaign=utm_campaign,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="Affiliate link not found")
        except AffiliateLinkError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return RedirectResponse(
            url=dest,
            status_code=302,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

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

    @app.get("/api/affiliate/guides", dependencies=[Depends(require_auth)])
    def affiliate_guides() -> dict[str, Any]:
        return {"guides": affiliate.list_guides()}

    @app.get("/api/affiliate/guides/{slug}", dependencies=[Depends(require_auth)])
    def affiliate_guide_detail(slug: str) -> dict[str, Any]:
        guide = affiliate.get_guide(slug)
        if not guide:
            raise HTTPException(status_code=404, detail="Guide not found")
        return {"guide": guide}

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
            return crew.run_loop(req.trade)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/crew/cortex", dependencies=[Depends(require_auth)])
    def crew_cortex(role: str | None = None, topic: str | None = None, limit: int = 50) -> dict[str, Any]:
        return {"entries": crew.cortex.recall(role=role, topic=topic, limit=max(1, min(limit, 200)))}

    return app


app = create_app()

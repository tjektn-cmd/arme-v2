# ARME v2 — Autonomous Revenue Machine Engine (AWS Edition)

A lean, single-process, human-governed rebuild of ARME engineered for **AWS** and launched from **AWS CloudShell**.

## Module 9 defaults
Ambient loops stay in plan/dry-run until you explicitly execute them. Shorts stay draft-only after Red Team review. Advanced Postiz schedule still requires Governance approval. Autopilot publishes a Pinterest Pin only after you Approve the Autopilot card. The task queue and cache need no extra containers on a 1 GB `t3.micro`.

## Key Upgrades over OG ARME
- **1 Modular FastAPI + SQLite (WAL) Service** instead of 60 crash-looping containers.
- **Closed-Loop Revenue Spine**:
  - `niche_builder`: Static storefront + product catalog generator (draft by default; public publish gated).
  - `supply_drop`: Order & checkout service with pluggable NOWPayments & Stripe adapters (dry-run default; live checkout & payouts gated). Signed webhooks mark verified payments as `paid` and track paid revenue separately from dry-run volume.
  - `local_sweep`: Real Google Places lead discovery with explicit `mock` mode when no API key is set (zero deceptive stubs). Re-running a sweep deduplicates on normalized business name + address.
  - `outreach`: Honest, compliance-first outreach with hard 10-message batch cap (simulated by default; live SMTP gated), suppression list, unsubscribe footer, and skip of already-contacted recipients.
  - `affiliate`: Tracked affiliate links (`/go/{slug}`) with click logging + analytics, and published comparison guides (`/guides/{slug}`). Starter SMB & trades programs are drafts with `unconfigured` links until you paste your own affiliate URL.
  - `crew`: Lightweight virtual-company crew: shared `cortex_memory`, a Strategist that drafts FTC-disclosed buying guides (LLM when `ARME_LLM_API_KEY` is set, otherwise deterministic templates), a Red Team auditor, and Governance-gated publishing (`publish_affiliate_guide`). LLM calls honor the daily spend cap and never log the API key.
  - `pulse`: Telemetry, pipeline run history, disk/spend guardrail watchdog, Morning Brief, and optional Telegram alerts.
- `demo_agency`: Operator-triggered pipeline that builds private preview storefronts for `no_website` / `needs_upgrade` leads, Red Team audits the copy, and queues outreach drafts for Governance.
- **Human-in-the-Loop Governance Gate**: Every money-moving action, live outreach batch, or public publish blocks in SQLite until approved via the Live Console or API.
- **Zero Hardcoded Secrets**: Env vars + optional AWS SSM Parameter Store / Secrets Manager loader.
- **Zero External Scanning / Fuzzer Code**: Scout Fuzzer is strictly excluded.

## Quick Local Run
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn arme_v2.main:app --reload
```

## LLM Strategist (optional)
Set `ARME_LLM_API_KEY` and optionally `ARME_LLM_PROVIDER` (`gemini` default, also `openai`, `xai`, `openrouter`, `anthropic`). Leave the key blank to keep template mode. The public config view exposes only `llm_configured`, `llm_provider`, and `llm_model`.

## AWS CloudShell Deployment
See `deploy/aws-cloudshell/README.md`.

## Affiliate & Crew API (authenticated unless noted)
- Public: `GET /go/{slug}` (302 to your affiliate URL; 400 if unconfigured, 404 if unknown), `GET /guides/{slug}` (published guides only).
- `GET|POST /api/affiliate/programs`, `PATCH /api/affiliate/programs/{id}`, `POST /api/affiliate/seed`
- `GET|POST /api/affiliate/links`, `PATCH /api/affiliate/links/{slug}` (set `destination_url` to your affiliate link)
- `GET /api/affiliate/analytics`, `GET /api/affiliate/guides`, `GET /api/affiliate/guides/{slug}`
- `POST /api/crew/strategist/generate`, `POST /api/crew/red-team/{slug}`, `POST /api/crew/guides/{slug}/submit`, `POST /api/crew/run`, `GET /api/crew/cortex`

Verified program list: `docs/affiliate-programs-smb-trades.md`.

## Foundation routes
- Public published storefronts: `GET /storefronts/{slug}/index.html`. Drafts require a Bearer token or `?preview_token=`.
- Public checkout (published storefronts only, dry-run default): `POST /storefronts/{slug}/checkout` and `POST /api/storefronts/{slug}/checkout`.
- Payment webhooks: `POST /api/webhooks/nowpayments` (HMAC-SHA512 IPN) and `POST /api/webhooks/stripe` (Stripe-Signature).
- Leads: `PATCH /api/local-sweep/leads/{id}`, `GET /api/local-sweep/leads.csv`.
- Outreach: `POST /api/outreach/from-leads`, `GET|POST /api/outreach/suppressions`, `GET /unsubscribe`.
- Ops: `GET /api/affiliate/clicks.csv`, `POST /api/ops/backup`, `python -m arme_v2.backup`.

## Phase 2 routes
- Demo Agency: `POST /api/pipeline/demo-agency` (dry-run default; queues outreach drafts with private preview URLs).
- Catalogs: `GET|POST /api/catalogs`, `GET /api/catalogs/{id}`, `POST /api/catalogs/{id}/import`. Build with `catalog_id` and optional `template=marketplace`.
- Revenue: `GET|POST /api/revenue/entries`, `POST /api/revenue/import`, `GET /api/revenue/summary`.
- Modules: `GET /api/modules`, `PATCH /api/modules/{module}` (`outreach`, `local_sweep`, `niche_builder`, `supply_drop`, `affiliate`, `crew`, `media_factory`, `shorts_composer`).
- Morning Brief: `GET /api/pulse/morning-brief`, `POST /api/pulse/morning-brief/notify`.
- Telegram: set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. Unset values no-op. `ARME_TELEGRAM_DRY_RUN` defaults to true.

## Phase 3 routes
- Public: `GET /guides` (published guides index), `GET /sitemap.xml` (published guides and storefronts only).
- Deposits: `POST /api/supply-drop/deposits`, `GET /api/supply-drop/deposits` (dry-run default; live checkout gated). Signed payment webhooks mark lead deposits paid, record lead-tied revenue, and set the lead to `won`.
- Distribution: `POST /api/affiliate/guides/{slug}/utm`, `POST /api/affiliate/guides/{slug}/social-draft`, `GET /api/affiliate/social-drafts` (drafts audited and queued; never auto-posted).
- Copywriter: `POST /api/crew/copywriter` (LLM when configured, deterministic fallback otherwise; Red Team audited).
- Trend Radar: `GET /api/trend-radar`, `POST /api/trend-radar/scan`.
- Scheduler: `GET|POST /api/scheduler/jobs`, `PATCH /api/scheduler/jobs/{id}`, `GET /api/scheduler/runs`, `POST /api/scheduler/tick`. Jobs may only read, draft, and queue Governance approvals.

## Autopilot
Semi-autonomous cycle: attribution kill/scale feedback → Crew swarm or Dropship Scout → tracked short-form draft → one Governance approval. Nothing posts until you approve.
- Console: `/console` opens on the **Autopilot** tab (status, approvals, scoreboard). **Advanced** keeps every existing module panel.
- `GET /api/autopilot/summary`, `POST /api/autopilot/config`, `POST /api/autopilot/run`
- `POST /api/autopilot/approvals/{id}/decide` with `{"decision":"approve"|"deny"}`. Approve uploads the Pin graphic and dispatches through Postiz (dry-run default). Live Pinterest posting uses `POSTIZ_DEFAULT_INTEGRATION_ID` and `POSTIZ_PINTEREST_BOARD_ID`.
- `GET /api/autopilot/media/{filename}` serves the generated 1000x1500 Pin PNG for console preview.
- Background loop runs one cycle every 24h only when `enabled=1`. Disabled during tests.

## Module 9, Postiz, link health, queue, and cache
- Ambient Loop Builder: `POST /api/media/ambient-loops`, `GET /api/media/jobs`, `POST /api/media/jobs/{id}/execute` (dry-run default; local FFmpeg stream-copy only when explicitly requested).
- Shorts Composer: `POST /api/media/shorts/compose`, `GET /api/media/shorts` (Red Team audited; tracked `/go/{slug}` UTM URL). Toggle `media_factory` / `shorts_composer` without restarting.
- Link health: `POST /api/links/health/scan`, `GET /api/links/health`, `GET /api/links/health/conversion`. Broken links and conversion warnings surface in Pulse, Morning Brief, and Telegram.
- Postiz: `POST /api/postiz/schedule`, `GET /api/postiz/posts`. Set `POSTIZ_API_KEY` and `POSTIZ_BASE_URL`. Dry-run is the default. Advanced live schedule/publish still requires Governance approval. Autopilot Approve is the publish gate for Pinterest Pins.
- Closed-loop UTM: `POST|GET /api/utm/campaigns`, `GET /api/utm/campaigns/performance`.
- Queue: `POST|GET /api/queue/jobs`, `GET /api/queue/metrics`, `POST /api/queue/tick`. Pulse alerts when depth exceeds `ARME_QUEUE_DEPTH_ALERT_THRESHOLD`.
- Cache: in-memory TTL/LRU by default. Set `REDIS_URL` to use Redis; unreachable Redis falls back to memory. `GET /api/cache/stats`.

# ARME v2 — Autonomous Revenue Machine Engine (AWS Edition)

A lean, single-process, human-governed rebuild of ARME engineered for **AWS** and launched from **AWS CloudShell**.

## Key Upgrades over OG ARME
- **1 Modular FastAPI + SQLite (WAL) Service** instead of 60 crash-looping containers.
- **Closed-Loop Revenue Spine**:
  - `niche_builder`: Static storefront + product catalog generator (draft by default; public publish gated).
  - `supply_drop`: Order & checkout service with pluggable NOWPayments & Stripe adapters (dry-run default; live checkout & payouts gated).
  - `local_sweep`: Real Google Places lead discovery with explicit `mock` mode when no API key is set (zero deceptive stubs).
  - `outreach`: Honest, compliance-first outreach with hard 10-message batch cap (simulated by default; live SMTP gated).
  - `pulse`: Telemetry, pipeline run history, and disk/spend guardrail watchdog.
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

## AWS CloudShell Deployment
See `deploy/aws-cloudshell/README.md`.

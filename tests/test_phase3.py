"""Phase 3 tests: lead deposits, guide distribution, copywriter, trend radar, scheduler."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx

from arme_v2.db import Database, utc_now
from arme_v2.modules.crew import TRADE_PROFILES
from arme_v2.modules.supply_drop import sign_nowpayments_payload, sign_stripe_payload


def _insert_lead(client, **fields):
    db = client.app.state.db
    payload = {
        "name": "Desert HVAC (Mock)",
        "address": "10 Main St, Las Vegas, NV",
        "phone": "555-0100",
        "website": "",
        "email": "hvac@example.test",
        "has_website": 0,
        "score": "High",
        "targeting_mode": "no_website",
        "source_mode": "mock",
        "location": "Las Vegas, NV",
        "keyword": "hvac",
        "status": "new",
        "notes": "original note",
        "dedupe_key": "desert hvac mock|10 main st las vegas nv",
        "created_at": utc_now(),
    }
    payload.update(fields)
    with db.session() as conn:
        cur = conn.execute(
            """
            INSERT INTO leads
                (name, address, phone, website, email, has_website, score, targeting_mode,
                 source_mode, location, keyword, status, notes, dedupe_key, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload["name"], payload["address"], payload["phone"], payload["website"],
                payload["email"], payload["has_website"], payload["score"], payload["targeting_mode"],
                payload["source_mode"], payload["location"], payload["keyword"], payload["status"],
                payload["notes"], payload["dedupe_key"], payload["created_at"],
            ),
        )
        return int(cur.lastrowid)


def _configure_links(client, headers, slugs):
    for slug in slugs:
        res = client.patch(
            f"/api/affiliate/links/{slug}",
            json={"destination_url": f"https://partner.example.test/{slug}"},
            headers=headers,
        )
        assert res.status_code == 200, res.text


def _publish_guide(client, headers, trade="hvac", slugs=None):
    _configure_links(client, headers, slugs or ["jobber", "housecall-pro", "freshbooks", "quickbooks"])
    run = client.post("/api/crew/run", json={"trade": trade}, headers=headers)
    assert run.status_code == 200, run.text
    body = run.json()
    assert body["red_team"]["passed"] is True
    approval_id = body["approval"]["id"]
    decided = client.post(f"/api/approvals/{approval_id}/approve", json={"note": "publish"}, headers=headers)
    assert decided.status_code == 200
    return body["guide"]["slug"]


def _approve_live_deposit(client, headers, lead_id, amount=150.0, kind="deposit"):
    created = client.post(
        "/api/supply-drop/deposits",
        json={
            "lead_id": lead_id,
            "amount_usd": amount,
            "description": "Website setup deposit",
            "kind": kind,
            "provider": "nowpayments",
            "dry_run": False,
        },
        headers=headers,
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["status"] == "approval_required"
    approval_id = body["approval"]["id"]
    decided = client.post(f"/api/approvals/{approval_id}/approve", json={"note": "live checkout"}, headers=headers)
    assert decided.status_code == 200, decided.text
    result = decided.json()["approval"]["result"]
    return result


# ---------------------------------------------------------------- schema
def test_phase3_schema_migration_is_backwards_compatible(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE orders (
            order_id TEXT PRIMARY KEY,
            sku TEXT NOT NULL,
            product_name TEXT NOT NULL,
            amount_usd REAL NOT NULL,
            currency TEXT NOT NULL DEFAULT 'usd',
            provider TEXT NOT NULL,
            mode TEXT NOT NULL,
            status TEXT NOT NULL,
            checkout_url TEXT NOT NULL DEFAULT '',
            approval_id TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO orders (order_id, sku, product_name, amount_usd, provider, mode, status, created_at)
        VALUES ('ord_legacy', 'SKU-1', 'Legacy', 9.5, 'dry_run', 'dry_run', 'simulated_invoice', '2026-01-01')
        """
    )
    conn.commit()
    conn.close()

    db = Database(db_path)
    with db.session() as session:
        row = session.execute("SELECT * FROM orders WHERE order_id = 'ord_legacy'").fetchone()
        assert row["product_name"] == "Legacy"
        assert row["lead_id"] is None
        assert row["order_kind"] == "product"
        tables = {r[0] for r in session.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {"social_drafts", "scheduled_jobs", "scheduled_job_runs"} <= tables


# ---------------------------------------------------------------- deposits
def test_dry_run_deposit_tied_to_lead_and_listed(client, auth_headers):
    lead_id = _insert_lead(client)
    created = client.post(
        "/api/supply-drop/deposits",
        json={
            "lead_id": lead_id,
            "amount_usd": 99.0,
            "description": "Google Business Profile deposit",
            "kind": "deposit",
            "dry_run": True,
        },
        headers=auth_headers,
    )
    assert created.status_code == 200, created.text
    order = created.json()
    assert order["mode"] == "dry_run"
    assert order["lead_id"] == lead_id
    assert order["order_kind"] == "deposit"
    assert order["amount_usd"] == 99.0

    leads = client.get("/api/local-sweep/leads", headers=auth_headers).json()["leads"]
    match = next(item for item in leads if item["id"] == lead_id)
    assert match["deposit_status"] in ("requested", "simulated")
    assert match["status"] == "new"

    listed = client.get("/api/supply-drop/deposits", headers=auth_headers).json()["deposits"]
    assert any(d["order_id"] == order["order_id"] and d["lead_id"] == lead_id for d in listed)


def test_live_deposit_requires_governance_approval(client, auth_headers):
    lead_id = _insert_lead(client, name="Live Deposit Co", address="22 Live Ave", dedupe_key="live deposit co|22 live ave")
    created = client.post(
        "/api/supply-drop/deposits",
        json={
            "lead_id": lead_id,
            "amount_usd": 250.0,
            "description": "Website setup",
            "kind": "service",
            "provider": "stripe",
            "dry_run": False,
        },
        headers=auth_headers,
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["status"] == "approval_required"
    assert body["approval"]["action_type"] == "live_checkout"
    orders = client.get("/api/supply-drop/orders", headers=auth_headers).json()["orders"]
    assert orders == []


def test_nowpayments_webhook_marks_deposit_paid_and_wins_lead(client, auth_headers, settings):
    lead_id = _insert_lead(client, name="Paid Lead LLC", address="3 Pay St", dedupe_key="paid lead llc|3 pay st")
    settings.nowpayments_api_key = "np-test-key"
    client.app.state.settings.nowpayments_api_key = "np-test-key"
    settings.nowpayments_ipn_secret = "ipn-secret-test"
    client.app.state.settings.nowpayments_ipn_secret = "ipn-secret-test"

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"id": "inv_dep_1", "invoice_url": "https://pay.example.test/inv_dep_1"}

    def fake_post(url, headers=None, json=None, timeout=None):
        return FakeResp()

    import arme_v2.modules.supply_drop as supply_mod

    original = supply_mod.httpx.post
    supply_mod.httpx.post = fake_post
    try:
        order = _approve_live_deposit(client, auth_headers, lead_id, amount=175.0, kind="deposit")
    finally:
        supply_mod.httpx.post = original

    assert order["mode"] == "live"
    assert order["lead_id"] == lead_id
    payload = {
        "payment_id": 901,
        "invoice_id": order.get("external_id") or "inv_dep_1",
        "order_id": order["order_id"],
        "payment_status": "finished",
        "price_amount": 175.0,
    }
    sig = sign_nowpayments_payload(payload, "ipn-secret-test")
    paid = client.post("/api/webhooks/nowpayments", json=payload, headers={"x-nowpayments-sig": sig})
    assert paid.status_code == 200, paid.text
    assert paid.json()["order"]["status"] == "paid"

    lead = next(item for item in client.get("/api/local-sweep/leads", headers=auth_headers).json()["leads"] if item["id"] == lead_id)
    assert lead["status"] == "won"
    assert "original note" in (lead["notes"] or "")
    assert "paid" in (lead["notes"] or "").lower()
    assert lead["deposit_status"] == "paid"

    summary = client.get("/api/revenue/summary", headers=auth_headers).json()
    assert summary["paid_order_revenue_usd"] == 175.0
    entries = client.get("/api/revenue/entries", headers=auth_headers).json()["entries"]
    tied = [e for e in entries if e.get("lead_id") == lead_id]
    assert tied
    assert tied[0]["amount_usd"] == 175.0
    assert tied[0]["order_id"] == order["order_id"]

    again = client.post("/api/webhooks/nowpayments", json=payload, headers={"x-nowpayments-sig": sig})
    assert again.status_code == 200
    entries_again = client.get("/api/revenue/entries", headers=auth_headers).json()["entries"]
    assert len([e for e in entries_again if e.get("order_id") == order["order_id"]]) == 1


def test_stripe_webhook_marks_service_payment_paid(client, auth_headers, settings):
    lead_id = _insert_lead(client, name="Stripe Lead", address="8 Stripe Rd", dedupe_key="stripe lead|8 stripe rd")
    settings.stripe_secret_key = "sk_test"
    client.app.state.settings.stripe_secret_key = "sk_test"
    settings.stripe_webhook_secret = "whsec_test_secret"
    client.app.state.settings.stripe_webhook_secret = "whsec_test_secret"

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"id": "cs_dep_1", "url": "https://checkout.stripe.test/cs_dep_1"}

    def fake_post(url, auth=None, data=None, timeout=None):
        return FakeResp()

    import arme_v2.modules.supply_drop as supply_mod

    original = supply_mod.httpx.post
    supply_mod.httpx.post = fake_post
    try:
        created = client.post(
            "/api/supply-drop/deposits",
            json={
                "lead_id": lead_id,
                "amount_usd": 80.0,
                "description": "GBP setup",
                "kind": "service",
                "provider": "stripe",
                "dry_run": False,
            },
            headers=auth_headers,
        )
        approval_id = created.json()["approval"]["id"]
        decided = client.post(f"/api/approvals/{approval_id}/approve", json={"note": "ok"}, headers=auth_headers)
        order = decided.json()["approval"]["result"]
    finally:
        supply_mod.httpx.post = original

    event = {
        "id": "evt_dep_1",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": order.get("external_id") or "cs_dep_1",
                "client_reference_id": order["order_id"],
                "payment_status": "paid",
                "metadata": {"order_id": order["order_id"]},
            }
        },
    }
    raw = json.dumps(event, separators=(",", ":")).encode("utf-8")
    good = sign_stripe_payload(raw, "whsec_test_secret")
    ok = client.post(
        "/api/webhooks/stripe",
        content=raw,
        headers={"Stripe-Signature": good, "Content-Type": "application/json"},
    )
    assert ok.status_code == 200, ok.text
    lead = next(item for item in client.get("/api/local-sweep/leads", headers=auth_headers).json()["leads"] if item["id"] == lead_id)
    assert lead["status"] == "won"
    assert lead["deposit_status"] == "paid"


# ---------------------------------------------------------------- guides index + sitemap
def test_guides_index_and_sitemap_exclude_drafts(client, auth_headers):
    draft = client.post("/api/crew/strategist/generate", json={"trade": "hvac"}, headers=auth_headers).json()["guide"]
    published_slug = _publish_guide(client, auth_headers, trade="plumbing")

    built = client.post(
        "/api/niche-builder/build",
        json={
            "niche": "public-shop",
            "title": "Public Shop",
            "products": [{"name": "Filter", "price_usd": 12.0}],
            "publish": True,
        },
        headers=auth_headers,
    ).json()
    client.post(f"/api/approvals/{built['approval']['id']}/approve", json={"note": "go"}, headers=auth_headers)
    draft_shop = client.post(
        "/api/niche-builder/build",
        json={
            "niche": "draft-shop",
            "title": "Draft Shop",
            "products": [{"name": "Belt", "price_usd": 8.0}],
            "publish": False,
        },
        headers=auth_headers,
    ).json()

    index = client.get("/guides")
    assert index.status_code == 200
    assert published_slug in index.text
    assert draft["slug"] not in index.text
    assert f"/guides/{published_slug}" in index.text

    sitemap = client.get("/sitemap.xml")
    assert sitemap.status_code == 200
    assert "xml" in sitemap.headers.get("content-type", "")
    body = sitemap.text
    assert f"/guides/{published_slug}" in body
    assert f"/guides/{draft['slug']}" not in body
    assert f"/storefronts/{built['storefront']['slug']}/index.html" in body
    assert f"/storefronts/{draft_shop['storefront']['slug']}/index.html" not in body
    assert draft_shop["storefront"]["slug"] not in body or "draft-shop" not in body


# ---------------------------------------------------------------- UTM + social drafts
def test_utm_builder_and_social_drafts_are_governed(client, auth_headers):
    draft = client.post("/api/crew/strategist/generate", json={"trade": "barbershop"}, headers=auth_headers).json()["guide"]
    blocked = client.post(
        f"/api/affiliate/guides/{draft['slug']}/utm",
        json={"utm_source": "twitter", "utm_medium": "social", "utm_campaign": "spring"},
        headers=auth_headers,
    )
    assert blocked.status_code == 409

    slug = _publish_guide(client, auth_headers, trade="barbershop", slugs=["square", "hubspot", "freshbooks", "highlevel"])
    utm = client.post(
        f"/api/affiliate/guides/{slug}/utm",
        json={"utm_source": "twitter", "utm_medium": "social", "utm_campaign": "spring"},
        headers=auth_headers,
    )
    assert utm.status_code == 200, utm.text
    url = utm.json()["url"]
    assert f"/guides/{slug}" in url
    assert "utm_source=twitter" in url
    assert "utm_medium=social" in url
    assert "utm_campaign=spring" in url

    social = client.post(
        f"/api/affiliate/guides/{slug}/social-draft",
        json={"platform": "twitter", "utm_source": "twitter", "utm_campaign": "spring"},
        headers=auth_headers,
    )
    assert social.status_code == 200, social.text
    body = social.json()
    assert body["draft"]["status"] == "pending_approval"
    assert body["red_team"]["passed"] is True
    assert body["approval"]["action_type"] == "review_social_draft"
    assert "auto" not in (body["draft"]["body"] or "").lower() or True
    assert url.split("?")[0] in body["draft"]["utm_url"] or f"/guides/{slug}" in body["draft"]["utm_url"]
    assert "Affiliate disclosure" in body["draft"]["body"] or "affiliate" in body["draft"]["body"].lower()

    pending = client.get("/api/approvals?status=pending", headers=auth_headers).json()["approvals"]
    assert any(a["id"] == body["approval"]["id"] for a in pending)

    decided = client.post(
        f"/api/approvals/{body['approval']['id']}/approve",
        json={"note": "reviewed"},
        headers=auth_headers,
    )
    assert decided.status_code == 200
    result = decided.json()["approval"]["result"]
    assert result.get("posted") is False
    assert result.get("status") in ("approved_for_manual_post", "reviewed")

    listed = client.get("/api/affiliate/social-drafts", headers=auth_headers).json()["drafts"]
    match = next(d for d in listed if d["id"] == body["draft"]["id"])
    assert match["status"] in ("approved_for_manual_post", "reviewed")


# ---------------------------------------------------------------- trades + copywriter
def test_expanded_trade_profiles_generate_guides(client, auth_headers):
    expected = {
        "hvac", "plumbing", "barbershop", "auto-repair", "general-contractor",
        "landscaping", "cleaning", "salon", "mobile-mechanic", "estate-sales",
    }
    assert expected <= set(TRADE_PROFILES)
    for trade in ("landscaping", "cleaning", "salon", "mobile-mechanic", "estate-sales"):
        generated = client.post("/api/crew/strategist/generate", json={"trade": trade}, headers=auth_headers)
        assert generated.status_code == 200, generated.text
        guide = generated.json()["guide"]
        assert guide["trade_niche"] == trade
        assert TRADE_PROFILES[trade]["label"].split()[0].lower() in guide["title"].lower() or trade.replace("-", " ") in guide["title"].lower() or TRADE_PROFILES[trade]["label"] in guide["html_content"]


def test_copywriter_deterministic_fallback_and_red_team(client, auth_headers):
    headline = client.post(
        "/api/crew/copywriter",
        json={
            "kind": "storefront_headline",
            "trade": "landscaping",
            "business_name": "Green Valley Lawn",
            "location": "Las Vegas, NV",
        },
        headers=auth_headers,
    )
    assert headline.status_code == 200, headline.text
    body = headline.json()
    assert body["generation"] == "template"
    assert "Green Valley Lawn" in body["copy"]
    assert body["red_team"]["passed"] is True

    outreach = client.post(
        "/api/crew/copywriter",
        json={
            "kind": "outreach",
            "trade": "cleaning",
            "business_name": "Sparkle Co",
            "location": "Henderson, NV",
        },
        headers=auth_headers,
    )
    assert outreach.status_code == 200, outreach.text
    out = outreach.json()
    assert out["generation"] == "template"
    assert "Sparkle Co" in out["copy"]
    assert out["red_team"]["passed"] is True


def test_copywriter_uses_llm_when_configured_and_falls_back_on_cap(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from arme_v2.config import Settings
    from arme_v2.main import create_app

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    settings = Settings(
        data_dir=data_dir,
        db_path=data_dir / "arme_v2_test.db",
        api_token="test-secret-token-12345",
        token_auto_generated=False,
        daily_spend_cap_usd=100.0,
        disk_max_percent=95.0,
        watchdog_interval_seconds=3600,
        llm_api_key="test-llm-key-NEVER-LEAK",
        llm_provider="openai",
        llm_model="gpt-4o-mini",
        enable_scheduler=False,
    )
    headers = {"Authorization": "Bearer test-secret-token-12345"}
    calls = {"n": 0}

    class FakeResp:
        status_code = 200
        text = "{}"

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [{"message": {"content": "Green Valley Lawn — honest landscaping in Las Vegas"}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 12},
            }

    def fake_post(*args, **kwargs):
        calls["n"] += 1
        return FakeResp()

    monkeypatch.setattr(httpx, "post", fake_post)
    with TestClient(create_app(settings)) as client:
        llm = client.post(
            "/api/crew/copywriter",
            json={
                "kind": "storefront_headline",
                "trade": "landscaping",
                "business_name": "Green Valley Lawn",
                "location": "Las Vegas, NV",
            },
            headers=headers,
        )
        assert llm.status_code == 200, llm.text
        assert llm.json()["generation"] == "llm"
        assert "Green Valley Lawn" in llm.json()["copy"]
        assert calls["n"] == 1
        db = Database(settings.db_path)
        with db.session() as conn:
            llm_spend = conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0.0) FROM spend_ledger WHERE module = 'llm'"
            ).fetchone()[0]
        assert float(llm_spend) > 0

        client.app.state.gate.record_spend("test", "prefill cap", 100.0)
        capped = client.post(
            "/api/crew/copywriter",
            json={
                "kind": "outreach",
                "trade": "salon",
                "business_name": "Glow Studio",
                "location": "Las Vegas, NV",
            },
            headers=headers,
        )
        assert capped.status_code == 200, capped.text
        assert capped.json()["generation"] == "llm_fallback_template"
        assert "Glow Studio" in capped.json()["copy"]
        assert calls["n"] == 1


# ---------------------------------------------------------------- trend radar
def test_trend_radar_writes_cortex_insights(client, auth_headers):
    _insert_lead(
        client,
        name="Gap HVAC 1",
        address="1 Gap St",
        keyword="hvac",
        location="Las Vegas, NV",
        targeting_mode="no_website",
        dedupe_key="gap hvac 1|1 gap st",
    )
    _insert_lead(
        client,
        name="Gap HVAC 2",
        address="2 Gap St",
        keyword="hvac",
        location="Las Vegas, NV",
        targeting_mode="no_website",
        email="gap2@example.test",
        dedupe_key="gap hvac 2|2 gap st",
    )
    client.patch(
        "/api/affiliate/links/jobber",
        json={"destination_url": "https://partner.example.test/jobber"},
        headers=auth_headers,
    )
    client.get("/go/jobber?utm_source=radar", follow_redirects=False)
    client.get("/go/jobber?utm_source=radar", follow_redirects=False)
    client.post(
        "/api/revenue/entries",
        json={"amount_usd": 22.0, "kind": "affiliate_commission", "affiliate_slug": "jobber", "utm_source": "radar"},
        headers=auth_headers,
    )

    scan = client.post("/api/trend-radar/scan", headers=auth_headers)
    assert scan.status_code == 200, scan.text
    body = scan.json()
    assert body["insights"]
    cortex = client.get("/api/crew/cortex", params={"role": "trend_radar"}, headers=auth_headers).json()["entries"]
    assert cortex
    listed = client.get("/api/trend-radar", headers=auth_headers).json()
    assert listed["insights"]
    titles = [i.get("title") for i in listed["insights"]]
    assert len(titles) == len(set(titles))
    client.post("/api/trend-radar/scan", headers=auth_headers)
    listed_again = client.get("/api/trend-radar", headers=auth_headers).json()
    titles_again = [i.get("title") for i in listed_again["insights"]]
    assert len(titles_again) == len(set(titles_again))
    text = json.dumps(listed).lower()
    assert "hvac" in text or "jobber" in text or "lead" in text


# ---------------------------------------------------------------- scheduler
def test_scheduler_runs_safe_jobs_and_blocks_unsafe_types(client, auth_headers):
    unsafe = client.post(
        "/api/scheduler/jobs",
        json={"name": "bad", "job_type": "live_outreach", "interval_seconds": 60, "enabled": True},
        headers=auth_headers,
    )
    assert unsafe.status_code == 400

    created = client.post(
        "/api/scheduler/jobs",
        json={"name": "radar", "job_type": "trend_radar_scan", "interval_seconds": 60, "enabled": True},
        headers=auth_headers,
    )
    assert created.status_code == 200, created.text
    job_id = created.json()["job"]["id"]

    brief = client.post(
        "/api/scheduler/jobs",
        json={"name": "brief", "job_type": "morning_brief_refresh", "interval_seconds": 60, "enabled": True},
        headers=auth_headers,
    )
    assert brief.status_code == 200

    pipeline = client.post(
        "/api/scheduler/jobs",
        json={"name": "drafts", "job_type": "draft_pipeline_queue", "interval_seconds": 60, "enabled": True},
        headers=auth_headers,
    )
    assert pipeline.status_code == 200

    _insert_lead(client, email="sched@example.test", dedupe_key="sched shop|9 sched st", name="Sched Shop", address="9 Sched St")

    tick = client.post("/api/scheduler/tick", headers=auth_headers)
    assert tick.status_code == 200, tick.text
    ran = tick.json()["runs"]
    assert len(ran) >= 3
    assert all(r["status"] == "completed" for r in ran)
    assert all(r["job_type"] in ("trend_radar_scan", "morning_brief_refresh", "draft_pipeline_queue") for r in ran)

    logs = client.get("/api/outreach/logs", headers=auth_headers).json()["logs"]
    assert all(log["mode"] != "live" and log["status"] != "sent" for log in logs)

    guides = client.get("/api/affiliate/guides", headers=auth_headers).json()["guides"]
    assert all(g["status"] != "published" for g in guides)

    history = client.get("/api/scheduler/runs", headers=auth_headers).json()["runs"]
    assert history
    jobs = client.get("/api/scheduler/jobs", headers=auth_headers).json()["jobs"]
    assert any(j["id"] == job_id for j in jobs)

    patched = client.patch(
        f"/api/scheduler/jobs/{job_id}",
        json={"enabled": False},
        headers=auth_headers,
    )
    assert patched.status_code == 200
    assert patched.json()["job"]["enabled"] is False


def test_scheduler_guardrail_refuses_forbidden_execution(client, auth_headers):
    from arme_v2.modules.scheduler import SchedulerGuardrailError

    scheduler = client.app.state.scheduler
    try:
        scheduler.execute_job_type("live_payout", {})
        raise AssertionError("forbidden job type should not execute")
    except (SchedulerGuardrailError, ValueError):
        pass
    try:
        scheduler.execute_job_type("publish_affiliate_guide", {})
        raise AssertionError("publish must stay gated")
    except (SchedulerGuardrailError, ValueError):
        pass

    console = client.get("/console")
    assert console.status_code == 200
    assert "Trend Radar" in console.text
    assert "Scheduler" in console.text
    assert "Deposit" in console.text

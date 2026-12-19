"""Tests for storefront checkout/privacy, payment webhooks, leads/outreach, Pulse, CSV, and backup."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from arme_v2.db import Database, normalize_lead_key
from arme_v2.modules.outreach import unsubscribe_token
from arme_v2.modules.supply_drop import sign_nowpayments_payload, sign_stripe_payload


def _build_storefront(client, headers, niche="Public Parts", publish=False):
    res = client.post(
        "/api/niche-builder/build",
        json={
            "niche": niche,
            "title": f"{niche} Store",
            "products": [{"name": "Filter", "price_usd": 19.99, "supplier": "OEM"}],
            "publish": publish,
        },
        headers=headers,
    )
    assert res.status_code == 200, res.text
    return res.json()


def _publish(client, headers, body):
    approval_id = body["approval"]["id"]
    decided = client.post(
        f"/api/approvals/{approval_id}/approve",
        json={"note": "publish"},
        headers=headers,
    )
    assert decided.status_code == 200
    assert decided.json()["approval"]["status"] == "executed"


def _insert_live_order(settings, order_id: str, provider: str, amount: float = 25.0, external_id: str = "") -> None:
    db = Database(settings.db_path)
    with db.session() as conn:
        conn.execute(
            """
            INSERT INTO orders
                (order_id, sku, product_name, amount_usd, currency, provider, mode, status,
                 checkout_url, approval_id, external_id, storefront_slug, paid_at, created_at)
            VALUES (?, 'SKU-LIVE', 'Live Widget', ?, 'usd', ?, 'live', 'checkout_created',
                    'https://pay.example.test', NULL, ?, '', NULL, '2026-12-19T00:00:00+00:00')
            """,
            (order_id, amount, provider, external_id),
        )


# ---------------------------------------------------------------- storefronts
def test_draft_storefront_requires_auth_or_preview_token(client, auth_headers):
    body = _build_storefront(client, auth_headers, niche="Draft Only Parts")
    slug = body["storefront"]["slug"]
    token = body["preview_token"]

    assert client.get(f"/storefronts/{slug}/index.html").status_code == 401
    assert client.get(f"/storefronts/{slug}/index.html", params={"preview_token": "wrong"}).status_code == 401
    assert client.get(f"/storefronts/{slug}/index.html", headers=auth_headers).status_code == 200
    assert client.get(f"/storefronts/{slug}/index.html", params={"preview_token": token}).status_code == 200
    assert client.get(
        f"/storefronts/{slug}/index.html",
        headers={"X-Preview-Token": token},
    ).status_code == 200


def test_published_storefront_is_public_and_checkout_works(client, auth_headers):
    body = _build_storefront(client, auth_headers, niche="Live Catalog", publish=True)
    slug = body["storefront"]["slug"]
    sku = body["products"][0]["sku"]

    assert client.get(f"/storefronts/{slug}/index.html").status_code == 401
    _publish(client, auth_headers, body)

    page = client.get(f"/storefronts/{slug}/index.html")
    assert page.status_code == 200
    assert f'action="/storefronts/{slug}/checkout"' in page.text
    assert "/api/supply-drop/orders" not in page.text

    denied = client.post(f"/api/storefronts/{slug}/checkout", json={"sku": sku, "dry_run": True})
    # published, so this should succeed without auth
    assert denied.status_code == 200
    order = denied.json()
    assert order["mode"] == "dry_run"
    assert order["status"] == "simulated_invoice"
    assert order["storefront_slug"] == slug

    form = client.post(f"/storefronts/{slug}/checkout", data={"sku": sku})
    assert form.status_code == 200
    assert "Order request received" in form.text

    live = client.post(
        f"/api/storefronts/{slug}/checkout",
        json={"sku": sku, "dry_run": False, "provider": "stripe"},
    )
    assert live.status_code == 200
    assert live.json()["status"] == "approval_required"


def test_public_checkout_rejects_drafts_and_foreign_skus(client, auth_headers):
    draft = _build_storefront(client, auth_headers, niche="Private Draft")
    other = _build_storefront(client, auth_headers, niche="Other Shop", publish=True)
    _publish(client, auth_headers, other)

    draft_checkout = client.post(
        f"/api/storefronts/{draft['storefront']['slug']}/checkout",
        json={"sku": draft["products"][0]["sku"]},
    )
    assert draft_checkout.status_code == 403

    foreign = client.post(
        f"/api/storefronts/{other['storefront']['slug']}/checkout",
        json={"sku": draft["products"][0]["sku"]},
    )
    assert foreign.status_code == 404


# ---------------------------------------------------------------- webhooks
def test_nowpayments_webhook_marks_paid_and_is_idempotent(client, auth_headers, settings):
    settings.nowpayments_ipn_secret = "ipn-secret-test"
    client.app.state.settings.nowpayments_ipn_secret = "ipn-secret-test"
    _insert_live_order(settings, "ord_now_1", "nowpayments", amount=42.5, external_id="inv_1")

    payload = {
        "payment_id": 555,
        "invoice_id": "inv_1",
        "order_id": "ord_now_1",
        "payment_status": "finished",
        "price_amount": 42.5,
    }
    bad = client.post("/api/webhooks/nowpayments", json=payload, headers={"x-nowpayments-sig": "deadbeef"})
    assert bad.status_code == 401

    sig = sign_nowpayments_payload(payload, "ipn-secret-test")
    ok = client.post("/api/webhooks/nowpayments", json=payload, headers={"x-nowpayments-sig": sig})
    assert ok.status_code == 200, ok.text
    assert ok.json()["order"]["status"] == "paid"

    again = client.post("/api/webhooks/nowpayments", json=payload, headers={"x-nowpayments-sig": sig})
    assert again.status_code == 200
    assert again.json()["already_paid"] is True

    metrics = client.get("/api/pulse/metrics", headers=auth_headers).json()["metrics"]
    assert metrics["paid_revenue_usd"] == 42.5
    assert metrics["orders_paid"] == 1


def test_nowpayments_webhook_ignores_unfinished_and_rejects_missing_secret(client, settings):
    payload = {"payment_id": 1, "order_id": "ord_x", "payment_status": "waiting"}
    missing = client.post("/api/webhooks/nowpayments", json=payload, headers={"x-nowpayments-sig": "abc"})
    assert missing.status_code == 401
    assert "NOWPAYMENTS_IPN_SECRET" in missing.json()["detail"]

    settings.nowpayments_ipn_secret = "ipn-secret-test"
    client.app.state.settings.nowpayments_ipn_secret = "ipn-secret-test"
    _insert_live_order(settings, "ord_wait", "nowpayments")
    payload["order_id"] = "ord_wait"
    sig = sign_nowpayments_payload(payload, "ipn-secret-test")
    ignored = client.post("/api/webhooks/nowpayments", json=payload, headers={"x-nowpayments-sig": sig})
    assert ignored.status_code == 200
    assert ignored.json()["ignored"] is True
    order = client.app.state.supply_drop.get_order("ord_wait")
    assert order["status"] != "paid"


def test_stripe_webhook_signature_and_paid_revenue(client, auth_headers, settings):
    settings.stripe_webhook_secret = "whsec_test_secret"
    client.app.state.settings.stripe_webhook_secret = "whsec_test_secret"
    _insert_live_order(settings, "ord_stripe_1", "stripe", amount=19.0, external_id="cs_test_1")

    event = {
        "id": "evt_123",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_test_1",
                "client_reference_id": "ord_stripe_1",
                "payment_status": "paid",
                "metadata": {"order_id": "ord_stripe_1"},
            }
        },
    }
    raw = json.dumps(event, separators=(",", ":")).encode("utf-8")

    bad = client.post(
        "/api/webhooks/stripe",
        content=raw,
        headers={"Stripe-Signature": "t=1,v1=nope", "Content-Type": "application/json"},
    )
    assert bad.status_code == 401

    stale = sign_stripe_payload(raw, "whsec_test_secret", timestamp=int(time.time()) - 10_000)
    stale_res = client.post(
        "/api/webhooks/stripe",
        content=raw,
        headers={"Stripe-Signature": stale, "Content-Type": "application/json"},
    )
    assert stale_res.status_code == 401

    good = sign_stripe_payload(raw, "whsec_test_secret")
    ok = client.post(
        "/api/webhooks/stripe",
        content=raw,
        headers={"Stripe-Signature": good, "Content-Type": "application/json"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["order"]["status"] == "paid"

    dup = client.post(
        "/api/webhooks/stripe",
        content=raw,
        headers={"Stripe-Signature": good, "Content-Type": "application/json"},
    )
    assert dup.status_code == 200
    assert dup.json()["already_paid"] is True

    overview = client.get("/api/overview", headers=auth_headers).json()
    assert overview["metrics"]["paid_revenue_usd"] == 19.0
    assert overview["modules"]["supply_drop"]["paid_revenue_usd"] == 19.0
    assert overview["config"]["public_base_url"]


def test_stripe_adapter_uses_configurable_public_base_url(settings):
    from arme_v2.modules.supply_drop import StripeAdapter

    adapter = StripeAdapter("sk_test", public_base_url="https://shop.example.test")
    captured = {}

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"id": "cs_1", "url": "https://checkout.stripe.test/cs_1"}

    def fake_post(url, auth=None, data=None, timeout=None):
        captured["data"] = data
        return FakeResp()

    import arme_v2.modules.supply_drop as sd

    original = sd.httpx.post
    sd.httpx.post = fake_post
    try:
        adapter.create_checkout("ord_abc", "Widget", 10.0)
    finally:
        sd.httpx.post = original
    assert captured["data"]["success_url"].startswith("https://shop.example.test/checkout/success")
    assert captured["data"]["cancel_url"].startswith("https://shop.example.test/checkout/cancel")
    assert "arme-v2.local" not in captured["data"]["success_url"]


def test_dry_run_orders_are_excluded_from_paid_revenue(client, auth_headers):
    prod = client.post(
        "/api/supply-drop/products",
        json={"name": "Dry Widget", "price_usd": 11.0},
        headers=auth_headers,
    ).json()["product"]
    client.post("/api/supply-drop/orders", json={"sku": prod["sku"], "dry_run": True}, headers=auth_headers)
    metrics = client.get("/api/pulse/metrics", headers=auth_headers).json()["metrics"]
    assert metrics["gross_order_volume_usd"] == 11.0
    assert metrics["dry_run_order_volume_usd"] == 11.0
    assert metrics["paid_revenue_usd"] == 0.0


# ---------------------------------------------------------------- leads / outreach
def test_lead_schema_migration_preserves_existing_rows(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            address TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            website TEXT NOT NULL DEFAULT '',
            has_website INTEGER NOT NULL DEFAULT 0,
            score TEXT NOT NULL DEFAULT 'Medium',
            targeting_mode TEXT NOT NULL DEFAULT 'all',
            source_mode TEXT NOT NULL DEFAULT 'mock',
            location TEXT NOT NULL DEFAULT '',
            keyword TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO leads (name, address, phone, website, created_at) VALUES (?, ?, ?, ?, ?)",
        ("Legacy Shop", "1 Main St", "555", "", "2026-01-01T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()

    db = Database(db_path)
    with db.session() as session:
        row = session.execute("SELECT * FROM leads WHERE name = 'Legacy Shop'").fetchone()
        assert row["email"] == ""
        assert row["status"] == "new"
        assert row["notes"] == ""
        assert row["dedupe_key"] == normalize_lead_key("Legacy Shop", "1 Main St")
        cols = {r[1] for r in session.execute("PRAGMA table_info(orders)").fetchall()}
        assert {"external_id", "paid_at", "storefront_slug"} <= cols


def test_local_sweep_deduplicates_normalized_name_and_address(client, auth_headers):
    first = client.post(
        "/api/local-sweep/run",
        json={"location": "Las Vegas, NV", "keyword": "appliance repair", "max_results": 4, "targeting_mode": "all"},
        headers=auth_headers,
    ).json()
    assert first["leads_saved"] >= 1
    second = client.post(
        "/api/local-sweep/run",
        json={"location": "Las Vegas, NV", "keyword": "appliance repair", "max_results": 4, "targeting_mode": "all"},
        headers=auth_headers,
    ).json()
    assert second["leads_saved"] == 0
    assert second["leads_skipped_duplicate"] == first["leads_saved"]
    stored = client.get("/api/local-sweep/leads", headers=auth_headers).json()["leads"]
    assert len(stored) == first["leads_saved"]
    assert stored[0]["status"] == "new"
    assert "email" in stored[0]


def test_update_lead_and_queue_outreach_from_leads(client, auth_headers, settings):
    settings.outreach_physical_address = "123 Market St, Las Vegas, NV 89101"
    client.app.state.settings.outreach_physical_address = "123 Market St, Las Vegas, NV 89101"

    sweep = client.post(
        "/api/local-sweep/run",
        json={"location": "Las Vegas, NV", "keyword": "hvac", "max_results": 3, "targeting_mode": "all"},
        headers=auth_headers,
    ).json()
    lead_id = sweep["leads"][0]["id"]
    updated = client.patch(
        f"/api/local-sweep/leads/{lead_id}",
        json={"email": "Owner@Shop.Example", "notes": "Call after 3pm", "status": "new"},
        headers=auth_headers,
    )
    assert updated.status_code == 200
    assert updated.json()["lead"]["email"] == "Owner@Shop.Example"
    assert updated.json()["lead"]["notes"] == "Call after 3pm"

    bad = client.patch(
        f"/api/local-sweep/leads/{lead_id}",
        json={"status": "vip"},
        headers=auth_headers,
    )
    assert bad.status_code == 400

    queued = client.post(
        "/api/outreach/from-leads",
        json={"lead_ids": [lead_id], "dry_run": True},
        headers=auth_headers,
    )
    assert queued.status_code == 200
    body = queued.json()
    assert body["mode"] == "dry_run"
    assert body["processed"] == 1
    assert "unsubscribe" in body["results"][0]["body"].lower()
    assert "123 Market St" in body["results"][0]["body"]

    refreshed = client.get("/api/local-sweep/leads", headers=auth_headers).json()["leads"]
    match = next(l for l in refreshed if l["id"] == lead_id)
    assert match["status"] == "contacted"

    again = client.post(
        "/api/outreach/from-leads",
        json={"lead_ids": [lead_id], "dry_run": True},
        headers=auth_headers,
    ).json()
    assert again["processed"] == 0
    assert again["leads_skipped_count"] == 1


def test_outreach_skips_suppressed_and_already_contacted(client, auth_headers, settings):
    add = client.post(
        "/api/outreach/suppressions",
        json={"email": "blocked@example.test", "reason": "opt-out"},
        headers=auth_headers,
    )
    assert add.status_code == 200
    listed = client.get("/api/outreach/suppressions", headers=auth_headers).json()["suppressions"]
    assert listed[0]["email"] == "blocked@example.test"

    first = client.post(
        "/api/outreach/batch",
        json={
            "recipients": [
                {"to": "blocked@example.test", "name": "Blocked"},
                {"to": "fresh@example.test", "name": "Fresh"},
            ],
            "dry_run": True,
        },
        headers=auth_headers,
    ).json()
    assert first["processed"] == 1
    assert first["results"][0]["to"] == "fresh@example.test"
    assert any(s["reason"] == "suppressed" for s in first["skipped"])

    second = client.post(
        "/api/outreach/batch",
        json={"recipients": [{"to": "fresh@example.test", "name": "Fresh"}], "dry_run": True},
        headers=auth_headers,
    ).json()
    assert second["processed"] == 0
    assert second["skipped"][0]["reason"] == "already_contacted"

    token = unsubscribe_token(settings.api_token, "fresh@example.test")
    unsub = client.get("/unsubscribe", params={"email": "fresh@example.test", "token": token})
    assert unsub.status_code == 200
    assert "unsubscribed" in unsub.text.lower()
    assert client.get("/unsubscribe", params={"email": "fresh@example.test", "token": "bad"}).status_code == 400

    removed = client.delete("/api/outreach/suppressions/blocked@example.test", headers=auth_headers)
    assert removed.status_code == 200
    assert client.get("/api/outreach/suppressions").status_code == 401


def test_outreach_from_leads_respects_batch_cap(client, auth_headers):
    ids = []
    db = client.app.state.db
    from arme_v2.db import utc_now

    with db.session() as conn:
        for i in range(12):
            cur = conn.execute(
                """
                INSERT INTO leads (name, address, email, status, notes, dedupe_key, created_at)
                VALUES (?, ?, ?, 'new', '', ?, ?)
                """,
                (f"Cap Shop {i}", f"{i} Cap St", f"cap{i}@example.test", f"cap shop {i}|{i} cap st", utc_now()),
            )
            ids.append(int(cur.lastrowid))
    res = client.post(
        "/api/outreach/from-leads",
        json={"lead_ids": ids, "dry_run": True},
        headers=auth_headers,
    ).json()
    assert res["processed"] == 10
    assert res["truncated_count"] == 2
    assert res["capped_at"] == 10


# ---------------------------------------------------------------- pulse / csv / backup
def test_pulse_includes_affiliate_metrics(client, auth_headers):
    client.patch(
        "/api/affiliate/links/jobber",
        json={"destination_url": "https://partner.example.test/jobber?ref=thomas"},
        headers=auth_headers,
    )
    assert client.get("/go/jobber", follow_redirects=False).status_code == 302
    metrics = client.get("/api/pulse/metrics", headers=auth_headers).json()["metrics"]
    assert metrics["affiliate_clicks_total"] == 1
    assert metrics["affiliate_links_configured"] == 1
    assert metrics["affiliate_guides_published"] == 0
    console = client.get("/console")
    assert "Affiliate Clicks" in console.text
    assert "Verified Revenue" in console.text


def test_csv_exports_require_auth_and_include_rows(client, auth_headers):
    assert client.get("/api/local-sweep/leads.csv").status_code == 401
    assert client.get("/api/affiliate/clicks.csv").status_code == 401

    client.post(
        "/api/local-sweep/run",
        json={"location": "Las Vegas, NV", "keyword": "plumbing", "max_results": 2, "targeting_mode": "all"},
        headers=auth_headers,
    )
    leads_csv = client.get("/api/local-sweep/leads.csv", headers=auth_headers)
    assert leads_csv.status_code == 200
    assert "text/csv" in leads_csv.headers["content-type"]
    assert "email" in leads_csv.text.splitlines()[0]
    assert "plumbing" in leads_csv.text.lower() or "Plumbing" in leads_csv.text

    client.patch(
        "/api/affiliate/links/square",
        json={"destination_url": "https://partner.example.test/square"},
        headers=auth_headers,
    )
    client.get("/go/square?utm_source=csv", follow_redirects=False)
    clicks_csv = client.get("/api/affiliate/clicks.csv", headers=auth_headers)
    assert clicks_csv.status_code == 200
    assert "utm_source" in clicks_csv.text.splitlines()[0]
    assert "square" in clicks_csv.text
    assert "csv" in clicks_csv.text


def test_sqlite_backup_endpoint_and_rotation(client, auth_headers, settings):
    assert client.post("/api/ops/backup").status_code == 401
    first = client.post("/api/ops/backup", json={"keep": 2}, headers=auth_headers)
    assert first.status_code == 200, first.text
    path = Path(first.json()["backup_path"])
    assert path.exists()
    conn = sqlite3.connect(str(path))
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "leads" in tables
        assert "orders" in tables
    finally:
        conn.close()

    time.sleep(1.1)
    client.post("/api/ops/backup", json={"keep": 2}, headers=auth_headers)
    time.sleep(1.1)
    third = client.post("/api/ops/backup", json={"keep": 2}, headers=auth_headers).json()
    listed = client.get("/api/ops/backups", headers=auth_headers).json()["backups"]
    assert len(listed) == 2
    assert third["kept"] == 2
    assert settings.db_path.exists()


def test_docs_use_stripe_secret_key_not_api_key():
    readme = Path("deploy/aws-cloudshell/README.md").read_text(encoding="utf-8")
    assert "STRIPE_SECRET_KEY" in readme
    assert "STRIPE_API_KEY" not in readme

"""Tests for Niche Builder storefronts and Supply Drop orders/payouts + approval gates."""

from __future__ import annotations


def test_niche_builder_generates_escaped_storefront_and_serves_preview(client, auth_headers):
    payload = {
        "niche": "Appliance Parts",
        "title": "Apex <script>alert(1)</script> Parts",
        "subtitle": "OEM replacements",
        "products": [
            {"name": "Water Filter", "price_usd": 29.99, "supplier": "OEM Direct"},
            {"name": "Drive Belt", "price_usd": 19.50, "supplier": "OEM Direct"},
        ],
        "publish": False,
    }
    res = client.post("/api/niche-builder/build", json=payload, headers=auth_headers)
    assert res.status_code == 200
    body = res.json()
    assert body["storefront"]["status"] == "draft"
    assert body.get("approval") is None
    assert len(body["products"]) == 2

    slug = body["storefront"]["slug"]
    token = body["preview_token"]
    assert client.get(f"/storefronts/{slug}/index.html").status_code == 401
    preview = client.get(f"/storefronts/{slug}/index.html", headers=auth_headers)
    assert preview.status_code == 200
    token_preview = client.get(f"/storefronts/{slug}/index.html", params={"preview_token": token})
    assert token_preview.status_code == 200
    assert "<script>alert(1)</script>" not in preview.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in preview.text
    assert "Water Filter" in preview.text
    assert "/api/supply-drop/orders" not in preview.text
    assert f"/storefronts/{slug}/checkout" in preview.text


def test_niche_builder_publish_requires_approval(client, auth_headers):
    payload = {
        "niche": "HVAC Filters",
        "title": "CleanAir Store",
        "products": [{"name": "MERV-13 Pack", "price_usd": 42.0}],
        "publish": True,
    }
    res = client.post("/api/niche-builder/build", json=payload, headers=auth_headers)
    assert res.status_code == 200
    body = res.json()
    assert body["storefront"]["status"] == "draft"
    approval_id = body["approval"]["id"]
    assert body["approval"]["status"] == "pending"

    # Approve and verify storefront transitions to published
    app_res = client.post(
        f"/api/approvals/{approval_id}/approve",
        json={"note": "Looks good"},
        headers=auth_headers,
    )
    assert app_res.status_code == 200
    assert app_res.json()["approval"]["status"] == "executed"

    sf_list = client.get("/api/niche-builder/storefronts", headers=auth_headers).json()["storefronts"]
    assert sf_list[0]["status"] == "published"


def test_supply_drop_dry_run_and_live_approval_gate(client, auth_headers):
    prod = client.post(
        "/api/supply-drop/products",
        json={"name": "Smart Thermostat", "price_usd": 45.0, "supplier": "Acme"},
        headers=auth_headers,
    ).json()["product"]

    # Dry-run order succeeds immediately
    dry = client.post(
        "/api/supply-drop/orders",
        json={"sku": prod["sku"], "dry_run": True},
        headers=auth_headers,
    )
    assert dry.status_code == 200
    assert dry.json()["mode"] == "dry_run"
    assert dry.json()["status"] == "simulated_invoice"

    # Live order is blocked pending approval
    live = client.post(
        "/api/supply-drop/orders",
        json={"sku": prod["sku"], "dry_run": False, "provider": "stripe"},
        headers=auth_headers,
    )
    assert live.status_code == 200
    live_body = live.json()
    assert live_body["status"] == "approval_required"
    approval_id = live_body["approval"]["id"]

    # Without live Stripe key, approving cleanly fails with an explicit error status (no silent fake live order)
    approved = client.post(
        f"/api/approvals/{approval_id}/approve",
        json={"note": "Test approval"},
        headers=auth_headers,
    )
    assert approved.status_code == 200
    assert approved.json()["approval"]["status"] == "failed"
    assert "STRIPE_SECRET_KEY" in approved.json()["approval"]["result"]["error"]


def test_payout_approval_and_daily_spend_cap(client, auth_headers):
    # Within cap ($60 <= $100)
    p1 = client.post(
        "/api/supply-drop/payouts",
        json={"amount_usd": 60.0, "destination": "bank-acct-ending-4242", "memo": "Weekly sweep"},
        headers=auth_headers,
    ).json()
    assert p1["status"] == "approval_required"

    exec1 = client.post(
        f"/api/approvals/{p1['approval']['id']}/approve",
        json={"note": "Approved by owner"},
        headers=auth_headers,
    )
    assert exec1.status_code == 200
    assert exec1.json()["approval"]["status"] == "executed"

    # Second payout ($50) would push total to $110 > $100 daily cap -> blocked at approval execution!
    p2 = client.post(
        "/api/supply-drop/payouts",
        json={"amount_usd": 50.0, "destination": "bank-acct-ending-4242", "memo": "Over-cap test"},
        headers=auth_headers,
    ).json()
    exec2 = client.post(
        f"/api/approvals/{p2['approval']['id']}/approve",
        json={"note": "Try exceed cap"},
        headers=auth_headers,
    )
    assert exec2.status_code == 409
    assert "daily spend cap" in exec2.json()["detail"].lower()

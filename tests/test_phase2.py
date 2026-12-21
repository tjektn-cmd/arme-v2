"""Phase 2 tests: demo agency, catalogs, revenue, toggles, Morning Brief, Telegram."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import httpx

from arme_v2.db import Database
from arme_v2.modules.telegram import TelegramNotifier


def _insert_lead(client, **fields):
    db = client.app.state.db
    from arme_v2.db import utc_now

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
        "notes": "",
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


def test_phase2_schema_migration_adds_new_tables(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE products (
            sku TEXT PRIMARY KEY,
            storefront_slug TEXT,
            name TEXT NOT NULL,
            price_usd REAL NOT NULL,
            supplier TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO products (sku, name, price_usd, created_at) VALUES ('SKU-1', 'Legacy', 9.5, '2026-01-01')"
    )
    conn.commit()
    conn.close()

    db = Database(db_path)
    with db.session() as session:
        row = session.execute("SELECT * FROM products WHERE sku = 'SKU-1'").fetchone()
        assert row["name"] == "Legacy"
        assert row["external_url"] == ""
        tables = {r[0] for r in session.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {"catalogs", "catalog_items", "revenue_entries", "module_toggles", "morning_briefs", "telegram_alerts"} <= tables


def test_demo_agency_pipeline_queues_preview_drafts(client, auth_headers):
    lead_id = _insert_lead(client)
    res = client.post("/api/pipeline/demo-agency", json={"lead_ids": [lead_id], "dry_run": True}, headers=auth_headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["dry_run"] is True
    assert body["status"] == "approval_required"
    assert body["outreach"]["queued_count"] == 1
    preview = body["previews"][0]
    assert preview["red_team"]["passed"] is True
    assert "preview_token=" in preview["preview_url"]
    slug = preview["storefront_slug"]
    token = preview["preview_token"]
    assert client.get(f"/storefronts/{slug}/index.html").status_code == 401
    page = client.get(f"/storefronts/{slug}/index.html", params={"preview_token": token})
    assert page.status_code == 200
    assert "Private draft" in page.text or "preview" in page.text.lower()

    approval_id = body["outreach"]["approval"]["id"]
    pending = client.get("/api/approvals?status=pending", headers=auth_headers).json()["approvals"]
    assert any(a["id"] == approval_id and a["action_type"] == "queued_outreach" for a in pending)
    decided = client.post(f"/api/approvals/{approval_id}/approve", json={"note": "ok"}, headers=auth_headers)
    assert decided.status_code == 200
    assert decided.json()["approval"]["status"] == "executed"
    logs = client.get("/api/outreach/logs", headers=auth_headers).json()["logs"]
    assert logs[0]["status"] == "simulated"


def test_demo_agency_respects_suppression_and_batch_cap(client, auth_headers):
    ids = []
    for i in range(12):
        ids.append(
            _insert_lead(
                client,
                name=f"Cap Biz {i}",
                address=f"{i} Cap Ave",
                email=f"capbiz{i}@example.test",
                dedupe_key=f"cap biz {i}|{i} cap ave",
            )
        )
    client.post(
        "/api/outreach/suppressions",
        json={"email": "capbiz0@example.test", "reason": "opt out"},
        headers=auth_headers,
    )
    res = client.post("/api/pipeline/demo-agency", json={"lead_ids": ids, "dry_run": True}, headers=auth_headers).json()
    assert res["outreach"]["queued_count"] == 10
    assert res["outreach"]["truncated_count"] == 1
    skipped_reasons = {s.get("reason") for s in res["skipped"]} | {s.get("reason") for s in res["outreach"]["skipped"]}
    assert "suppressed" in skipped_reasons


def test_catalog_csv_import_and_marketplace_storefront(client, auth_headers):
    created = client.post("/api/catalogs", json={"name": "Parts CSV"}, headers=auth_headers)
    assert created.status_code == 200, created.text
    catalog_id = created.json()["catalog"]["id"]
    csv_text = (
        "name,price_usd,sku,supplier,category,description,external_url\n"
        "OEM Filter,19.99,SKU-F1,OEM,filters,Direct fit,https://www.ebay.com/itm/example-filter\n"
        "Drive Belt,12.50,SKU-B1,OEM,belts,Reinforced,https://retail.example.test/belt\n"
    )
    imported = client.post(
        f"/api/catalogs/{catalog_id}/import",
        json={"csv_text": csv_text},
        headers=auth_headers,
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["imported"] == 2

    built = client.post(
        "/api/niche-builder/build",
        json={
            "niche": "marketplace-parts",
            "title": "Link-out Parts",
            "catalog_id": catalog_id,
            "template": "marketplace",
            "products": [],
        },
        headers=auth_headers,
    )
    assert built.status_code == 200, built.text
    slug = built.json()["storefront"]["slug"]
    token = built.json()["preview_token"]
    page = client.get(f"/storefronts/{slug}/index.html", params={"preview_token": token})
    assert page.status_code == 200
    assert "View listing" in page.text
    assert "https://www.ebay.com/itm/example-filter" in page.text
    assert "/checkout" not in page.text
    assert built.json()["storefront"]["template"] == "marketplace"


def test_revenue_logging_csv_and_earnings_ranking(client, auth_headers):
    client.patch(
        "/api/affiliate/links/jobber",
        json={"destination_url": "https://partner.example.test/jobber"},
        headers=auth_headers,
    )
    client.get("/go/jobber?utm_source=brief", follow_redirects=False)
    logged = client.post(
        "/api/revenue/entries",
        json={
            "amount_usd": 40.0,
            "kind": "affiliate_commission",
            "affiliate_slug": "jobber",
            "utm_source": "brief",
            "description": "Jobber referral",
        },
        headers=auth_headers,
    )
    assert logged.status_code == 200, logged.text
    csv_text = "kind,amount_usd,description,affiliate_slug,guide_slug,utm_source\nmanual,15.5,cash sale,,,\n"
    imported = client.post("/api/revenue/import", json={"csv_text": csv_text}, headers=auth_headers)
    assert imported.status_code == 200, imported.text
    summary = client.get("/api/revenue/summary", headers=auth_headers).json()
    assert summary["affiliate_commission_usd"] == 40.0
    assert summary["manual_revenue_usd"] == 15.5
    assert summary["verified_revenue_usd"] == 55.5
    jobber = next(r for r in summary["links_by_earnings"] if r["slug"] == "jobber")
    assert jobber["earnings_usd"] == 40.0
    assert jobber["click_count"] == 1
    metrics = client.get("/api/pulse/metrics", headers=auth_headers).json()["metrics"]
    assert metrics["verified_revenue_usd"] == 55.5
    analytics = client.get("/api/affiliate/analytics", headers=auth_headers).json()
    assert analytics["links_by_earnings"][0]["slug"] == "jobber"


def test_module_toggles_block_action_endpoints(client, auth_headers):
    listed = client.get("/api/modules", headers=auth_headers).json()["modules"]
    names = {m["module"] for m in listed}
    assert names == {
        "outreach",
        "local_sweep",
        "niche_builder",
        "supply_drop",
        "affiliate",
        "crew",
        "media_factory",
        "shorts_composer",
    }
    paused = client.patch("/api/modules/outreach", json={"enabled": False}, headers=auth_headers)
    assert paused.status_code == 200
    blocked = client.post(
        "/api/outreach/batch",
        json={"recipients": [{"to": "a@example.test", "name": "A"}], "dry_run": True},
        headers=auth_headers,
    )
    assert blocked.status_code == 409
    assert "disabled" in blocked.json()["detail"]
    client.patch("/api/modules/outreach", json={"enabled": True}, headers=auth_headers)
    ok = client.post(
        "/api/outreach/batch",
        json={"recipients": [{"to": "a@example.test", "name": "A"}], "dry_run": True},
        headers=auth_headers,
    )
    assert ok.status_code == 200

    client.patch("/api/modules/local_sweep", json={"enabled": False}, headers=auth_headers)
    sweep = client.post(
        "/api/local-sweep/run",
        json={"location": "Las Vegas, NV", "keyword": "hvac", "max_results": 2},
        headers=auth_headers,
    )
    assert sweep.status_code == 409
    client.patch("/api/modules/local_sweep", json={"enabled": True}, headers=auth_headers)


def test_morning_brief_and_console_layout(client, auth_headers):
    _insert_lead(client, email="brief@example.test", dedupe_key="brief shop|1 brief st", name="Brief Shop", address="1 Brief St")
    client.post(
        "/api/supply-drop/payouts",
        json={"amount_usd": 5.0, "destination": "ops"},
        headers=auth_headers,
    )
    brief = client.get("/api/pulse/morning-brief", headers=auth_headers)
    assert brief.status_code == 200, brief.text
    body = brief.json()
    assert body["pending_approvals_count"] >= 1
    assert body["new_leads_count"] >= 1
    assert "verified_revenue_usd" in body
    assert "watchdog_alerts" in body
    console = client.get("/console")
    assert console.status_code == 200
    assert "Morning Brief" in console.text
    assert "Human-in-the-Loop Approval Queue" in console.text
    assert "viewport" in console.text
    html = console.text
    assert html.index("Morning Brief") < html.index("System Guardrails")
    assert html.index("Approval Queue") < html.index("System Guardrails")


def test_telegram_noop_and_mocked_send(client, auth_headers, settings, monkeypatch):
    alerts = client.get("/api/telegram/alerts", headers=auth_headers).json()
    assert alerts["configured"] is False

    settings.telegram_bot_token = "test-bot-token"
    settings.telegram_chat_id = "12345"
    settings.telegram_dry_run = True
    notifier = TelegramNotifier(client.app.state.db, settings)
    dry = notifier.notify("pending_approval", "dry run message")
    assert dry["status"] == "dry_run"
    assert dry["sent"] is False

    settings.telegram_dry_run = False
    calls = []

    class FakeResp:
        def raise_for_status(self):
            return None

    def fake_post(url, json=None, timeout=None):
        calls.append({"url": url, "json": json})
        return FakeResp()

    monkeypatch.setattr(httpx, "post", fake_post)
    # pytest sets PYTEST_CURRENT_TEST, so live network stays blocked even if dry_run is false.
    blocked = notifier.notify("paid_order", "should not hit network in tests")
    assert blocked["status"] == "dry_run"
    assert calls == []

    try:
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        sent = notifier.notify("watchdog", "disk alert")
        assert sent["status"] == "sent"
        assert calls and "api.telegram.org" in calls[0]["url"]
        assert "test-bot-token" in calls[0]["url"]
    finally:
        settings.telegram_dry_run = True
        settings.telegram_bot_token = ""
        settings.telegram_chat_id = ""

    pushed = client.post("/api/pulse/morning-brief/notify", headers=auth_headers)
    assert pushed.status_code == 200
    assert pushed.json()["telegram"]["status"] in ("noop", "dry_run")

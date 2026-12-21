"""Autopilot pipeline, admin APIs, and simplified /console tabs."""

from __future__ import annotations

import sqlite3

from fastapi.testclient import TestClient

from arme_v2.db import Database, utc_now
from arme_v2.main import create_app
from arme_v2.modules.autopilot import AUTOPILOT_DISPATCH_ACTION, DEFAULT_PUBLIC_BASE_URL


def test_autopilot_tables_and_default_config(client, auth_headers, settings):
    db = Database(settings.db_path)
    with db.session() as conn:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "autopilot_config" in tables
        assert "autopilot_runs" in tables
        row = conn.execute("SELECT * FROM autopilot_config WHERE id = 1").fetchone()
        assert row is not None
        assert int(row["enabled"]) == 0
        assert row["mode"] == "semi_autonomous"
        assert row["focus"] == "highlevel"
        assert row["public_base_url"] == DEFAULT_PUBLIC_BASE_URL
        assert int(row["daily_posts"]) == 1

    summary = client.get("/api/autopilot/summary", headers=auth_headers)
    assert summary.status_code == 200, summary.text
    cfg = summary.json()["config"]
    assert cfg["enabled"] is False
    assert cfg["mode"] == "semi_autonomous"
    assert cfg["focus"] == "highlevel"
    assert cfg["daily_posts"] == 1


def test_autopilot_endpoints_require_auth(client):
    assert client.get("/api/autopilot/summary").status_code in (401, 403)
    assert client.post("/api/autopilot/config", json={"enabled": True}).status_code in (401, 403)
    assert client.post("/api/autopilot/run", json={}).status_code in (401, 403)
    assert client.post(
        "/api/autopilot/approvals/apr_missing/decide", json={"decision": "approve"}
    ).status_code in (401, 403)
    assert client.get("/api/autopilot/media/pin-demo.png").status_code in (401, 403)


def test_autopilot_config_update(client, auth_headers):
    res = client.post(
        "/api/autopilot/config",
        json={
            "enabled": True,
            "mode": "semi_autonomous",
            "focus": "dropship",
            "public_base_url": "https://example.test",
            "daily_posts": 3,
        },
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    cfg = res.json()["config"]
    assert cfg["enabled"] is True
    assert cfg["focus"] == "dropship"
    assert cfg["public_base_url"] == "https://example.test"
    assert cfg["daily_posts"] == 3

    bad = client.post("/api/autopilot/config", json={"focus": "unknown"}, headers=auth_headers)
    assert bad.status_code == 400

    off = client.post("/api/autopilot/config", json={"enabled": False}, headers=auth_headers)
    assert off.status_code == 200
    assert off.json()["config"]["enabled"] is False
    assert off.json()["config"]["focus"] == "dropship"


def test_run_cycle_highlevel_queues_approval_with_tracked_url(client, auth_headers):
    client.post(
        "/api/autopilot/config",
        json={"daily_posts": 5, "public_base_url": "https://18-217-138-45.sslip.io"},
        headers=auth_headers,
    )
    res = client.post("/api/autopilot/run", json={"focus": "highlevel"}, headers=auth_headers)
    assert res.status_code == 200, res.text
    body = res.json()
    run = body["run"]
    approval = body["approval"]
    assert run["status"] == "awaiting_approval"
    assert run["focus"] == "highlevel"
    assert run["approval_id"] == approval["id"]
    assert approval["status"] == "pending"
    assert approval["module"] == "autopilot"
    assert approval["action_type"] == AUTOPILOT_DISPATCH_ACTION
    payload = approval["payload"]
    assert payload["tracked_url"].startswith(
        "https://18-217-138-45.sslip.io/free-setup?utm_source=pinterest&utm_medium=organic&utm_campaign="
    )
    assert payload["tracked_url"] in payload["post_copy"]
    assert payload["platform"] == "pinterest"
    assert payload["title"]
    assert payload["pin_filename"].endswith(".png")
    assert payload["pin_media_url"] == f"/api/autopilot/media/{payload['pin_filename']}"
    steps = {s["step"] for s in run["steps"]}
    assert {"attribution_feedback", "research", "draft_utm", "approval_queue"} <= steps
    research = next(s for s in run["steps"] if s["step"] == "research")
    assert research["citation_passed"] is True

    summary = client.get("/api/autopilot/summary", headers=auth_headers).json()
    pending = summary["pending_approvals"]
    assert len(pending) == 1
    item = pending[0]
    assert item["id"] == approval["id"]
    assert item["title"]
    assert item["preview"]
    assert item["tracked_url"] == payload["tracked_url"]
    assert item["platform"] == payload["platform"]
    assert item["pin_filename"] == payload["pin_filename"]
    assert item["created_at"]
    assert summary["postiz"]["mode_label"] == "Postiz: Dry-run"
    assert "POSTIZ_API_KEY" not in str(summary)
    media = client.get(payload["pin_media_url"], headers=auth_headers)
    assert media.status_code == 200
    assert media.headers["content-type"].startswith("image/png")
    assert media.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert "clicks" in summary["scoreboard"]
    assert "leads" in summary["scoreboard"]
    assert "scheduled_posts" in summary["scoreboard"]
    assert "top_winner" in summary["scoreboard"]
    assert "kill_flags" in summary["scoreboard"]
    assert summary["status"]["last_run"]["id"] == run["id"]


def test_run_cycle_dropship_and_attribution_avoid_kill(client, auth_headers, settings):
    client.post("/api/autopilot/config", json={"daily_posts": 5, "focus": "dropship"}, headers=auth_headers)
    created = client.post(
        "/api/dropship/products",
        json={
            "title": "Magnetic cable organizer",
            "niche": "desk accessories",
            "unit_cost_usd": 8,
            "shipping_cost_usd": 4,
            "sale_price_usd": 49.99,
        },
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text

    # Seed a killed campaign so the cycle must not reuse that slug.
    db = Database(settings.db_path)
    with db.session() as conn:
        conn.execute(
            """
            INSERT INTO utm_events
                (event_type, target_path, slug, utm_source, utm_medium, utm_campaign,
                 utm_content, utm_term, revenue_usd, referrer, notes, created_at)
            VALUES ('click', '/free-setup', 'highlevel', 'social', 'organic',
                    'dropship-magnetic-cable-organizer', '', '', 0, '', '', '2020-01-01T00:00:00+00:00')
            """
        )
        now = utc_now()
        for _ in range(30):
            conn.execute(
                """
                INSERT INTO utm_events
                    (event_type, target_path, slug, utm_source, utm_medium, utm_campaign,
                     utm_content, utm_term, revenue_usd, referrer, notes, created_at)
                VALUES ('click', '/free-setup', 'highlevel', 'social', 'organic',
                        'dropship-magnetic-cable-organizer', '', '', 0, '', '', ?)
                """,
                (now,),
            )

    res = client.post("/api/autopilot/run", json={}, headers=auth_headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["run"]["status"] == "awaiting_approval"
    assert body["run"]["focus"] == "dropship"
    campaign = body["approval"]["payload"]["campaign_slug"]
    assert campaign != "dropship-magnetic-cable-organizer"
    assert "/free-setup?utm_source=pinterest&utm_medium=organic&utm_campaign=" in body["approval"]["payload"]["tracked_url"]


def test_approve_dispatches_to_postiz_dry_run(client, auth_headers):
    client.post("/api/autopilot/config", json={"daily_posts": 5}, headers=auth_headers)
    ran = client.post("/api/autopilot/run", json={"focus": "highlevel"}, headers=auth_headers)
    assert ran.status_code == 200, ran.text
    approval_id = ran.json()["approval"]["id"]

    decided = client.post(
        f"/api/autopilot/approvals/{approval_id}/decide",
        json={"decision": "approve"},
        headers=auth_headers,
    )
    assert decided.status_code == 200, decided.text
    body = decided.json()
    assert body["decision"] == "approve"
    assert body["approval"]["status"] == "executed"
    dispatch = body["dispatch"]
    assert dispatch["dry_run"] is True
    assert dispatch["posted"] is False
    assert dispatch["post"]["status"] in ("dry_run", "planned")

    posts = client.get("/api/postiz/posts", headers=auth_headers).json()["posts"]
    assert posts
    assert ran.json()["approval"]["payload"]["tracked_url"] in posts[0]["content"]

    summary = client.get("/api/autopilot/summary", headers=auth_headers).json()
    assert summary["pending_approvals"] == []
    assert summary["scoreboard"]["scheduled_posts"] >= 1


def test_deny_skips_postiz_dispatch(client, auth_headers):
    client.post("/api/autopilot/config", json={"daily_posts": 5}, headers=auth_headers)
    ran = client.post("/api/autopilot/run", json={"focus": "highlevel"}, headers=auth_headers)
    approval_id = ran.json()["approval"]["id"]
    before = client.get("/api/postiz/posts", headers=auth_headers).json()["posts"]

    decided = client.post(
        f"/api/autopilot/approvals/{approval_id}/decide",
        json={"decision": "deny"},
        headers=auth_headers,
    )
    assert decided.status_code == 200, decided.text
    body = decided.json()
    assert body["decision"] == "deny"
    assert body["approval"]["status"] == "rejected"
    assert body["dispatch"] is None

    after = client.get("/api/postiz/posts", headers=auth_headers).json()["posts"]
    assert len(after) == len(before)
    summary = client.get("/api/autopilot/summary", headers=auth_headers).json()
    assert summary["pending_approvals"] == []


def test_decide_rejects_unknown_and_non_autopilot_approvals(client, auth_headers):
    missing = client.post(
        "/api/autopilot/approvals/apr_does_not_exist/decide",
        json={"decision": "approve"},
        headers=auth_headers,
    )
    assert missing.status_code == 404

    queued = client.post(
        "/api/supply-drop/payouts",
        json={"amount_usd": 5.0, "destination": "ops"},
        headers=auth_headers,
    )
    assert queued.status_code == 200, queued.text
    other_id = queued.json()["approval"]["id"]
    bad = client.post(
        f"/api/autopilot/approvals/{other_id}/decide",
        json={"decision": "approve"},
        headers=auth_headers,
    )
    assert bad.status_code == 400


def test_skip_does_not_consume_daily_post_cap(client, auth_headers):
    ran = client.post("/api/autopilot/run", json={"focus": "highlevel"}, headers=auth_headers)
    assert ran.status_code == 200, ran.text
    approval_id = ran.json()["approval"]["id"]
    skipped = client.post(
        f"/api/autopilot/approvals/{approval_id}/decide",
        json={"decision": "deny"},
        headers=auth_headers,
    )
    assert skipped.status_code == 200, skipped.text
    again = client.post("/api/autopilot/run", json={"focus": "highlevel"}, headers=auth_headers)
    assert again.status_code == 200, again.text
    assert again.json()["run"]["status"] == "awaiting_approval"
    assert again.json()["approval"]["id"] != approval_id


def test_console_renders_autopilot_and_advanced_tabs(client):
    html = client.get("/console").text
    assert "Autopilot" in html
    assert "Advanced" in html
    assert 'id="autopilotTab"' in html
    assert 'id="advancedTab"' in html
    assert "Autopilot Status" in html
    assert "Run Cycle Now" in html
    assert "All caught up" in html
    assert "Scoreboard" in html
    assert "Scheduled Posts" in html
    assert "/api/autopilot/summary" in html
    assert "/api/autopilot/approvals/" in html
    assert "esc(item.preview)" in html
    assert "esc(item.tracked_url)" in html
    assert "Postiz: Dry-run" in html
    assert "Postiz: Live (Pinterest)" in html
    assert "apPostizBadge" in html
    assert "data-pin-src" in html
    assert "/api/autopilot/media/" in html or "pin_media_url" in html
    # Advanced keeps every existing module section and XSS helper.
    for label in (
        "Dropship Scout",
        "Crew Research Plans (swarm)",
        "Attribution &amp; Kill/Scale",
        "Offer Leads",
        "Shorts Composer",
        "Postiz Distribution",
        "Link Conversion Health",
        "Task Queue",
        "Human-in-the-Loop Approval Queue",
        "Morning Brief",
    ):
        assert label in html
    assert "function esc(v)" in html
    assert html.index("Autopilot Status") < html.index("Dropship Scout")


def test_existing_schema_upgrade_keeps_rows(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE leads (id INTEGER PRIMARY KEY, name TEXT, address TEXT)")
    conn.execute("INSERT INTO leads (name, address) VALUES ('Keep Me', '1 Main')")
    conn.commit()
    conn.close()

    db = Database(db_path)
    with db.session() as session:
        tables = {
            r[0]
            for r in session.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "autopilot_config" in tables
        assert "autopilot_runs" in tables
        kept = session.execute("SELECT name FROM leads WHERE name = 'Keep Me'").fetchone()
        assert kept is not None
        cfg = session.execute("SELECT enabled, mode, focus FROM autopilot_config WHERE id = 1").fetchone()
        assert int(cfg["enabled"]) == 0


def test_create_app_starts_with_autopilot_disabled_in_tests(settings):
    app = create_app(settings)
    with TestClient(app) as tc:
        res = tc.get("/health")
        assert res.status_code == 200
        assert app.state.autopilot._task is None

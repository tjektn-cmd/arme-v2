"""Tests for closed-loop UTM attribution, 14-day kill-or-scale scoring and bundle audit fixes."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from arme_v2.db import Database
from arme_v2.modules.attribution import sanitize_utm, verdict_for

CLAIM = {
    "name": "Dana Lopez",
    "business_name": "Lopez Heating & Air",
    "trade": "HVAC",
    "email": "dana@example.test",
}
TAG = "utm_source=TikTok&utm_medium=Social&utm_campaign=Missed%20Call&utm_content=Hook-A&utm_term=hvac"


def _events(settings, event_type=None):
    conn = sqlite3.connect(str(settings.db_path))
    conn.row_factory = sqlite3.Row
    try:
        if event_type:
            rows = conn.execute("SELECT * FROM utm_events WHERE event_type = ? ORDER BY id", (event_type,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM utm_events ORDER BY id").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _configure_highlevel(client, auth_headers):
    r = client.patch(
        "/api/affiliate/links/highlevel",
        json={"destination_url": "https://affiliate.example.test/?sref=test"},
        headers=auth_headers,
    )
    assert r.status_code == 200


def _backdate(settings, source, days):
    old = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    conn = sqlite3.connect(str(settings.db_path))
    try:
        conn.execute("UPDATE utm_events SET created_at = ? WHERE utm_source = ?", (old, source))
        conn.commit()
    finally:
        conn.close()


def _group(summary, source):
    matches = [g for g in summary["groups"] if g["utm_source"] == source]
    assert matches, f"no group for {source}: {summary['groups']}"
    return matches[0]


# ------------------------------------------------------------------ schema / sqlite
def test_utm_events_table_and_indexes(client, settings):
    conn = sqlite3.connect(str(settings.db_path))
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(utm_events)").fetchall()}
        idx = {r[1] for r in conn.execute("PRAGMA index_list(utm_events)").fetchall()}
    finally:
        conn.close()
    assert {
        "id", "event_type", "target_path", "slug", "utm_source", "utm_medium", "utm_campaign",
        "utm_content", "utm_term", "revenue_usd", "referrer", "notes", "created_at",
    } <= cols
    assert {"idx_utm_events_campaign", "idx_utm_events_source_content"} <= idx


def test_sqlite_wal_and_busy_timeout(settings):
    db = Database(settings.db_path)
    assert db.journal_mode().lower() == "wal"
    conn = db.connect()
    try:
        assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) >= 5000
    finally:
        conn.close()


def test_schema_upgrade_is_idempotent(settings):
    Database(settings.db_path)
    Database(settings.db_path)  # second init must not fail on existing tables


# ------------------------------------------------------------------ sanitizer
def test_sanitize_utm():
    assert sanitize_utm("  TikTok ") == "tiktok"
    assert sanitize_utm("Missed Call Launch") == "missed-call-launch"
    assert sanitize_utm('<script>alert("x")</script>') == "scriptalertx/script"
    assert sanitize_utm("a" * 200) == "a" * 80
    assert sanitize_utm(None) == ""
    assert sanitize_utm({"x": 1}) == ""


# ------------------------------------------------------------------ public capture
def test_go_click_records_sanitized_utm(client, auth_headers, settings):
    _configure_highlevel(client, auth_headers)
    r = client.get(f"/go/highlevel?{TAG}", follow_redirects=False, headers={"referer": "https://social.example/"})
    assert r.status_code == 302
    assert r.headers["location"].startswith("https://affiliate.example.test/")
    ev = _events(settings, "click")
    assert len(ev) == 1
    e = ev[0]
    assert e["slug"] == "highlevel" and e["target_path"] == "/go/highlevel"
    assert (e["utm_source"], e["utm_medium"], e["utm_campaign"], e["utm_content"], e["utm_term"]) == (
        "tiktok", "social", "missed-call", "hook-a", "hvac")
    assert e["referrer"] == "https://social.example/"


def test_go_click_without_utm_records_direct(client, auth_headers, settings):
    _configure_highlevel(client, auth_headers)
    assert client.get("/go/highlevel", follow_redirects=False).status_code == 302
    ev = _events(settings, "click")
    assert len(ev) == 1 and ev[0]["utm_source"] == "direct"


def test_go_unconfigured_or_unknown_does_not_record_click(client, settings):
    client.get("/go/jobber", follow_redirects=False)
    client.get("/go/does-not-exist", follow_redirects=False)
    assert _events(settings, "click") == []


def test_go_redirect_survives_tracking_failure(client, auth_headers, monkeypatch):
    _configure_highlevel(client, auth_headers)
    from arme_v2.modules import attribution

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(attribution.AttributionService, "record", boom)
    r = client.get("/go/highlevel?utm_source=x", follow_redirects=False)
    assert r.status_code == 302


def test_offer_view_recorded_and_utm_propagated(client, settings):
    r = client.get(f"/offer/highlevel?{TAG}")
    assert r.status_code == 200
    ev = _events(settings, "offer_view")
    assert len(ev) == 1 and ev[0]["utm_source"] == "tiktok" and ev[0]["utm_content"] == "hook-a"
    body = r.text
    # hidden fields in the claim form
    for k, v in (("utm_source", "tiktok"), ("utm_medium", "social"), ("utm_campaign", "missed-call"),
                 ("utm_content", "hook-a"), ("utm_term", "hvac")):
        assert f'<input type="hidden" name="{k}" value="{v}">' in body
    # CTA links carry the original attribution
    assert body.count("/go/highlevel?utm_source=tiktok") == 2
    assert "utm_campaign=missed-call" in body and "utm_content=hook-a" in body
    assert "utm_source=offer-highlevel" not in body


def test_offer_page_without_utm_keeps_defaults(client, settings):
    body = client.get("/offer/highlevel").text
    assert 'href="/go/highlevel?utm_source=offer-highlevel&amp;utm_campaign=hero"' in body
    assert 'href="/go/highlevel?utm_source=offer-highlevel&amp;utm_campaign=form"' in body
    assert 'type="hidden" name="utm_' not in body
    ev = _events(settings, "offer_view")
    assert len(ev) == 1 and ev[0]["utm_source"] == "direct"


def test_offer_cta_keeps_placement_when_no_content(client):
    body = client.get("/offer/highlevel?utm_source=fb").text
    assert "utm_source=fb&amp;utm_content=hero" in body
    assert "utm_source=fb&amp;utm_content=form" in body


def test_offer_page_escapes_malicious_utm(client, settings):
    payload = '"><script>alert(1)</script>'
    r = client.get("/offer/highlevel", params={"utm_source": payload, "utm_content": "'><img src=x onerror=alert(2)>"})
    assert r.status_code == 200
    body = r.text
    assert "<script>alert(1)</script>" not in body
    assert "<img src=x" not in body
    assert 'value=""><script' not in body
    for e in _events(settings, "offer_view"):
        assert "<" not in e["utm_source"] and '"' not in e["utm_source"] and "'" not in e["utm_content"]


def test_free_setup_preserves_utm(client):
    r = client.get(f"/free-setup?{TAG}&evil=<x>", follow_redirects=False)
    assert r.status_code == 302
    loc = r.headers["location"]
    assert loc.startswith("/offer/highlevel?")
    q = parse_qs(urlsplit(loc).query)
    assert q["utm_source"] == ["tiktok"] and q["utm_content"] == ["hook-a"]
    assert "evil" not in q


def test_claim_json_logs_lead_claim(client, settings):
    payload = dict(CLAIM, utm_source="TikTok", utm_campaign="Missed Call", utm_content="Hook-A")
    r = client.post("/offer/highlevel/claim", json=payload)
    assert r.status_code == 201
    ev = _events(settings, "lead_claim")
    assert len(ev) == 1
    assert ev[0]["utm_source"] == "tiktok" and ev[0]["utm_campaign"] == "missed-call" and ev[0]["utm_content"] == "hook-a"
    assert ev[0]["notes"].startswith("offer_lead_id=")


def test_claim_form_logs_lead_claim(client, settings):
    r = client.post("/offer/highlevel/claim", data=dict(CLAIM, utm_source="facebook", utm_content="hook-b"))
    assert r.status_code == 201
    ev = _events(settings, "lead_claim")
    assert len(ev) == 1 and ev[0]["utm_source"] == "facebook" and ev[0]["utm_content"] == "hook-b"


def test_claim_without_utm_is_direct(client, settings):
    assert client.post("/offer/highlevel/claim", json=CLAIM).status_code == 201
    ev = _events(settings, "lead_claim")
    assert len(ev) == 1 and ev[0]["utm_source"] == "direct"


def test_invalid_or_honeypot_claim_not_logged(client, settings):
    assert client.post("/offer/highlevel/claim", json={"name": ""}).status_code == 422
    assert client.post("/offer/highlevel/claim", json=dict(CLAIM, website="spam.example")).status_code == 201
    assert _events(settings, "lead_claim") == []


def test_full_funnel_end_to_end(client, auth_headers, settings):
    _configure_highlevel(client, auth_headers)
    page = client.get("/free-setup?utm_source=tiktok&utm_campaign=launch&utm_content=hook-a", follow_redirects=True)
    assert page.status_code == 200
    assert client.get("/go/highlevel?utm_source=tiktok&utm_campaign=launch&utm_content=hook-a", follow_redirects=False).status_code == 302
    assert client.post("/offer/highlevel/claim", json=dict(CLAIM, utm_source="tiktok", utm_campaign="launch", utm_content="hook-a")).status_code == 201
    s = client.get("/api/attribution/summary", headers=auth_headers).json()
    g = _group(s, "tiktok")
    assert (g["offer_views"], g["clicks"], g["lead_claims"]) == (1, 1, 1)
    assert g["click_through_rate_pct"] == 100.0 and g["claim_rate_pct"] == 100.0


# ------------------------------------------------------------------ admin endpoints + auth
ADMIN = [
    ("post", "/api/attribution/link", {"path": "/offer/highlevel"}),
    ("post", "/api/attribution/conversions", {"slug": "highlevel", "revenue_usd": 10}),
    ("get", "/api/attribution/summary", None),
    ("get", "/api/attribution/events", None),
    ("get", "/api/crew/plans", None),
    ("get", "/api/overview", None),
    ("get", "/api/dropship/products", None),
]


@pytest.mark.parametrize("method,path,body", ADMIN)
def test_admin_endpoints_require_auth(client, method, path, body):
    fn = getattr(client, method)
    kwargs = {"json": body} if body is not None else {}
    assert fn(path, **kwargs).status_code == 401
    bad = dict(kwargs, headers={"Authorization": "Bearer wrong-token"})
    assert fn(path, **bad).status_code == 403


def test_link_builder(client, auth_headers):
    r = client.post(
        "/api/attribution/link",
        json={"path": "/offer/highlevel", "utm_source": "TikTok", "utm_medium": "Social",
              "utm_campaign": "Missed Call", "utm_content": "Hook A"},
        headers=auth_headers,
    )
    assert r.status_code == 200
    data = r.json()
    assert data["url"] == (
        "http://testserver/offer/highlevel?utm_source=tiktok&utm_medium=social&utm_campaign=missed-call&utm_content=hook+a"
    ) or data["url"].startswith("http://testserver/offer/highlevel?")
    q = parse_qs(urlsplit(data["url"]).query)
    assert q["utm_campaign"] == ["missed-call"] and q["utm_content"] == ["hook-a"]
    r2 = client.post("/api/attribution/link", json={"path": "guides/hvac", "base_url": "https://example.com/",
                                                   "utm_source": "x"}, headers=auth_headers)
    assert r2.json()["url"] == "https://example.com/guides/hvac?utm_source=x"


@pytest.mark.parametrize("path", ["https://evil.example/", "//evil.example/x", "/offer/<script>", "javascript:alert(1)"])
def test_link_builder_rejects_unsafe_paths(client, auth_headers, path):
    r = client.post("/api/attribution/link", json={"path": path}, headers=auth_headers)
    assert r.status_code == 422


def test_link_builder_rejects_bad_base(client, auth_headers):
    r = client.post("/api/attribution/link", json={"path": "/offer/highlevel", "base_url": "javascript:alert(1)"},
                    headers=auth_headers)
    assert r.status_code == 422


def test_record_conversion(client, auth_headers, settings):
    r = client.post("/api/attribution/conversions", json={
        "slug": "highlevel", "revenue_usd": 97.456, "utm_source": "TikTok", "utm_campaign": "Launch",
        "utm_content": "Hook-A", "notes": "payout confirmed"}, headers=auth_headers)
    assert r.status_code == 201
    c = r.json()["conversion"]
    assert c["event_type"] == "conversion" and c["revenue_usd"] == 97.46 and c["utm_source"] == "tiktok"
    assert client.post("/api/attribution/conversions", json={"slug": "highlevel", "revenue_usd": -1},
                       headers=auth_headers).status_code == 422
    assert client.post("/api/attribution/conversions", json={"slug": "", "revenue_usd": 1},
                       headers=auth_headers).status_code == 422


# ------------------------------------------------------------------ verdicts
def test_verdict_rules_unit():
    assert verdict_for(offer_views=0, clicks=0, lead_claims=0, conversions=1, age_days=1)[0] == "scale"
    assert verdict_for(offer_views=0, clicks=5, lead_claims=2, conversions=0, age_days=1)[0] == "scale"
    assert verdict_for(offer_views=60, clicks=30, lead_claims=0, conversions=0, age_days=15)[0] == "kill"
    assert verdict_for(offer_views=50, clicks=0, lead_claims=0, conversions=0, age_days=14)[0] == "kill"
    assert verdict_for(offer_views=60, clicks=30, lead_claims=0, conversions=0, age_days=10)[0] == "keep_testing"
    assert verdict_for(offer_views=60, clicks=30, lead_claims=1, conversions=0, age_days=20)[0] == "keep_testing"
    assert verdict_for(offer_views=10, clicks=10, lead_claims=0, conversions=0, age_days=30)[0] == "keep_testing"


def test_summary_scale_by_claims(client, auth_headers, settings):
    _configure_highlevel(client, auth_headers)
    for _ in range(5):
        client.get("/go/highlevel?utm_source=scale-src&utm_campaign=c1&utm_content=h1", follow_redirects=False)
    for i in range(2):
        client.post("/offer/highlevel/claim", json=dict(CLAIM, email=f"s{i}@example.test", utm_source="scale-src",
                                                        utm_campaign="c1", utm_content="h1"))
    g = _group(client.get("/api/attribution/summary?days=14", headers=auth_headers).json(), "scale-src")
    assert g["verdict"] == "scale" and g["clicks"] == 5 and g["lead_claims"] == 2
    assert g["verdict_reason"]


def test_summary_scale_by_conversion(client, auth_headers):
    client.post("/api/attribution/conversions", json={"slug": "highlevel", "revenue_usd": 50, "utm_source": "conv-src"},
                headers=auth_headers)
    s = client.get("/api/attribution/summary", headers=auth_headers).json()
    g = _group(s, "conv-src")
    assert g["verdict"] == "scale" and g["conversions"] == 1 and g["revenue_usd"] == 50.0
    assert s["totals"]["revenue_usd"] >= 50.0


def test_summary_kill_after_14_days(client, auth_headers, settings):
    _configure_highlevel(client, auth_headers)
    for _ in range(25):
        client.get("/go/highlevel?utm_source=kill-src&utm_campaign=c2", follow_redirects=False)
    g = _group(client.get("/api/attribution/summary", headers=auth_headers).json(), "kill-src")
    assert g["verdict"] == "keep_testing"  # too young to kill
    _backdate(settings, "kill-src", 15)
    g = _group(client.get("/api/attribution/summary?days=30", headers=auth_headers).json(), "kill-src")
    assert g["verdict"] == "kill" and g["age_days"] >= 14


def test_summary_kill_by_views(client, auth_headers, settings):
    for _ in range(50):
        client.get("/offer/highlevel?utm_source=views-src")
    _backdate(settings, "views-src", 20)
    g = _group(client.get("/api/attribution/summary?days=60", headers=auth_headers).json(), "views-src")
    assert g["verdict"] == "kill" and g["offer_views"] == 50


def test_summary_keep_testing_low_traffic_old(client, auth_headers, settings):
    for _ in range(3):
        client.get("/offer/highlevel?utm_source=slow-src")
    _backdate(settings, "slow-src", 30)
    g = _group(client.get("/api/attribution/summary?days=60", headers=auth_headers).json(), "slow-src")
    assert g["verdict"] == "keep_testing"


def test_overview_includes_attribution(client, auth_headers):
    client.get("/offer/highlevel?utm_source=ov")
    ov = client.get("/api/overview", headers=auth_headers).json()
    assert ov["utm_events_count"] >= 1
    h = ov["attribution_highlights"]
    assert {"scale_count", "kill_count", "total_revenue_usd"} <= set(h)


# ------------------------------------------------------------------ console audit fixes
def test_console_has_swarm_toggle_plans_and_attribution(client):
    html = client.get("/console").text
    assert 'id="crewSwarm" checked' in html
    assert "use_swarm: useSwarm" in html
    assert "Crew Research Plans (swarm)" in html and "/api/crew/plans" in html
    assert "Attribution &amp; Kill/Scale" in html
    assert "/api/attribution/summary?days=14" in html and "/api/attribution/link" in html


def test_console_swarm_flag_runs_swarm(client, auth_headers):
    r = client.post("/api/crew/run", json={"trade": "hvac", "use_swarm": True}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["use_swarm"] is True
    plans = client.get("/api/crew/plans", headers=auth_headers).json()
    assert plans["count"] >= 1

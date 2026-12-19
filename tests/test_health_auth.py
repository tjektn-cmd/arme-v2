"""Tests for health, SQLite WAL mode, Live Console HTML, and Bearer auth."""

from __future__ import annotations


def test_health_endpoint_and_wal_mode(client):
    res = client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["service"] == "arme-v2"
    assert body["db_journal_mode"] == "wal"
    assert body["status"] in ("ok", "warning")
    assert "disk_percent" in body
    assert "daily_spend_cap_usd" in body


def test_live_console_html_returns_200(client):
    for route in ("/", "/console"):
        res = client.get(route)
        assert res.status_code == 200
        assert "text/html" in res.headers["content-type"]
        assert "Live Console" in res.text
        assert "Human-in-the-Loop Approval Queue" in res.text


def test_bearer_auth_blocks_unauthenticated_and_wrong_token(client, auth_headers):
    assert client.get("/api/overview").status_code in (401, 403)
    bad = client.get("/api/overview", headers={"Authorization": "Bearer wrong-token"})
    assert bad.status_code in (401, 403)

    ok = client.get("/api/overview", headers=auth_headers)
    assert ok.status_code == 200
    data = ok.json()
    assert "modules" in data
    assert "guardrails" in data
    # Raw API token must never be echoed back
    assert "test-secret-token-12345" not in ok.text

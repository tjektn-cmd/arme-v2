"""Tests for Local Sweep (mock & live) and Outreach (honest copy, 10-cap, approval gate)."""

from __future__ import annotations

import smtplib

import httpx


def test_local_sweep_explicit_mock_mode_and_targeting(client, auth_headers):
    res = client.post(
        "/api/local-sweep/run",
        json={"location": "Las Vegas, NV", "keyword": "appliance repair", "max_results": 5, "targeting_mode": "no_website"},
        headers=auth_headers,
    )
    assert res.status_code == 200
    body = res.json()
    assert body["source_mode"] == "mock"
    assert body["leads_saved"] >= 1
    assert all(lead["website"] == "" for lead in body["leads"])

    stored = client.get("/api/local-sweep/leads", headers=auth_headers).json()["leads"]
    assert len(stored) == body["leads_saved"]


def test_local_sweep_live_google_places_mocked(client, auth_headers, monkeypatch):
    client.app.state.settings.google_places_api_key = "fake-places-key"

    class FakeResponse:
        def __init__(self, data):
            self._data = data

        def raise_for_status(self):
            return None

        def json(self):
            return self._data

    def fake_get(url, params=None, timeout=None):
        if "textsearch" in url:
            return FakeResponse(
                {
                    "status": "OK",
                    "results": [{"place_id": "place_1", "name": "Desert Cooling LLC", "rating": 4.9, "user_ratings_total": 88}],
                }
            )
        return FakeResponse(
            {
                "status": "OK",
                "result": {
                    "name": "Desert Cooling LLC",
                    "formatted_address": "123 Sahara Ave, Las Vegas, NV",
                    "formatted_phone_number": "702-555-0199",
                    "website": "",
                    "rating": 4.9,
                    "user_ratings_total": 88,
                },
            }
        )

    monkeypatch.setattr(httpx, "get", fake_get)

    res = client.post(
        "/api/local-sweep/run",
        json={"location": "Las Vegas, NV", "keyword": "hvac", "max_results": 3, "targeting_mode": "all"},
        headers=auth_headers,
    )
    assert res.status_code == 200
    body = res.json()
    assert body["source_mode"] == "live"
    assert body["leads_saved"] == 1
    assert body["leads"][0]["name"] == "Desert Cooling LLC"


def test_outreach_dry_run_default_honest_pitch_and_hard_10_cap(client, auth_headers):
    recipients = [{"to": f"shop{i}@example.test", "name": f"Shop {i}"} for i in range(15)]
    res = client.post(
        "/api/outreach/batch",
        json={"recipients": recipients, "dry_run": True},
        headers=auth_headers,
    )
    assert res.status_code == 200
    body = res.json()
    assert body["mode"] == "dry_run"
    assert body["processed"] == 10
    assert body["capped_at"] == 10
    assert body["truncated_count"] == 5

    logs = client.get("/api/outreach/logs", headers=auth_headers).json()["logs"]
    assert len(logs) == 10
    # Ensure zero deceptive vulnerability-scan language
    assert "vulnerability" not in logs[0]["subject"].lower()
    assert logs[0]["mode"] == "dry_run"


def test_outreach_live_send_blocked_until_approved_and_executes_when_approved(client, auth_headers, monkeypatch):
    # Configure fake SMTP credentials on settings
    s = client.app.state.settings
    s.smtp_host = "smtp.example.test"
    s.smtp_user = "sender@example.test"
    s.smtp_pass = "app-password"

    sent_messages = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=15):
            self.host = host

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def starttls(self):
            return None

        def login(self, user, pwd):
            return None

        def sendmail(self, from_addr, to_addrs, msg):
            sent_messages.append(msg)

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)

    # Request live send -> must be blocked in pending_approval with 0 messages sent
    res = client.post(
        "/api/outreach/batch",
        json={"recipients": [{"to": "owner@localshop.test", "name": "Local Shop"}], "dry_run": False},
        headers=auth_headers,
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "approval_required"
    assert len(sent_messages) == 0

    # Approve -> now SMTP sends exactly 1 message
    approval_id = body["approval"]["id"]
    app_res = client.post(
        f"/api/approvals/{approval_id}/approve",
        json={"note": "Verified recipient list"},
        headers=auth_headers,
    )
    assert app_res.status_code == 200
    assert app_res.json()["approval"]["status"] == "executed"
    assert len(sent_messages) == 1

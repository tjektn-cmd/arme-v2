"""Tests for Pulse telemetry, guardrails, closed-loop pipeline, and approval state integrity."""

from __future__ import annotations


def test_closed_loop_pipeline_and_pulse_metrics(client, auth_headers):
    res = client.post(
        "/api/pipeline/closed-loop",
        json={"niche": "appliance-parts", "title": "Closed Loop Store", "location": "Las Vegas, NV", "keyword": "appliance repair"},
        headers=auth_headers,
    )
    assert res.status_code == 200
    body = res.json()
    assert body["run"]["status"] == "completed"
    assert body["metrics"]["leads_saved"] >= 1
    assert body["metrics"]["outreach_simulated"] == 1

    runs = client.get("/api/pulse/runs", headers=auth_headers).json()["runs"]
    assert len(runs) == 1

    metrics = client.get("/api/pulse/metrics", headers=auth_headers).json()
    assert metrics["metrics"]["storefronts_total"] == 1
    assert metrics["metrics"]["orders_total"] == 1
    assert metrics["metrics"]["outreach_total"] == 1
    assert metrics["guardrails"]["status"] in ("ok", "warning")


def test_guardrails_endpoint_and_reject_conflict(client, auth_headers):
    g = client.get("/api/guardrails", headers=auth_headers)
    assert g.status_code == 200
    assert "disk_percent" in g.json()

    # Create a pending approval and reject it, then confirm re-deciding returns 409
    p = client.post(
        "/api/supply-drop/payouts",
        json={"amount_usd": 10.0, "destination": "test-dest"},
        headers=auth_headers,
    ).json()
    aid = p["approval"]["id"]

    rej = client.post(f"/api/approvals/{aid}/reject", json={"note": "No thanks"}, headers=auth_headers)
    assert rej.status_code == 200
    assert rej.json()["approval"]["status"] == "rejected"

    again = client.post(f"/api/approvals/{aid}/approve", json={"note": "Retry"}, headers=auth_headers)
    assert again.status_code == 409

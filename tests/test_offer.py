"""Tests for the HighLevel offer landing page and SQLite lead-capture flow."""

from __future__ import annotations

from arme_v2.db import Database


VALID_LEAD = {
    "name": "Alex Rivera",
    "business_name": "Rivera HVAC",
    "trade": "hvac",
    "email": "alex@rivera-hvac.test",
    "phone": "702-555-0142",
    "highlevel_signup_confirmed": 1,
    "notes": "Missed calls after 5pm",
}


def _lead_count(settings) -> int:
    db = Database(settings.db_path)
    with db.session() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM offer_leads").fetchone()[0])


def test_offer_leads_table_created_without_disturbing_existing_data(settings):
    db = Database(settings.db_path)
    with db.session() as conn:
        conn.execute(
            """
            INSERT INTO leads (name, address, phone, website, email, has_website, score,
                               targeting_mode, source_mode, location, keyword, status, notes,
                               dedupe_key, created_at)
            VALUES ('Keep Me', '1 Main', '', '', '', 0, 'Medium', 'all', 'mock', 'LV', 'hvac',
                    'new', '', 'keep-me|1-main', '2026-01-01T00:00:00+00:00')
            """
        )
        tables_before = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

    db2 = Database(settings.db_path)
    with db2.session() as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "offer_leads" in tables
        assert tables_before <= tables
        kept = conn.execute("SELECT name FROM leads WHERE name = 'Keep Me'").fetchone()
        assert kept is not None
        cols = {r[1] for r in conn.execute("PRAGMA table_info(offer_leads)").fetchall()}
        assert cols >= {
            "id",
            "offer_slug",
            "name",
            "business_name",
            "trade",
            "email",
            "phone",
            "highlevel_signup_confirmed",
            "notes",
            "status",
            "created_at",
        }
        indexes = conn.execute("PRAGMA index_list(offer_leads)").fetchall()
        index_cols = []
        for idx in indexes:
            cols_for_idx = [r[2] for r in conn.execute(f"PRAGMA index_info({idx[1]})").fetchall()]
            index_cols.append(tuple(cols_for_idx))
        assert ("offer_slug", "created_at") in index_cols


def test_offer_landing_page_is_honest_and_mobile_first(client):
    res = client.get("/offer/highlevel")
    assert res.status_code == 200
    assert "text/html" in res.headers["content-type"]
    html = res.text
    assert 'name="viewport"' in html
    assert "How it works" in html
    assert "instant missed-call SMS reply" in html.lower() or "Instant missed-call SMS reply" in html
    assert "2-way SMS inbox" in html or "2-way sms inbox" in html.lower()
    assert "online booking calendar" in html.lower()
    assert "new-lead alerts" in html.lower() or "New-lead alerts" in html
    assert 'href="/go/highlevel?utm_source=offer-highlevel&amp;utm_campaign=hero"' in html
    assert 'target="_blank"' in html
    assert "Claim Your Free Setup" in html
    assert 'action="/offer/highlevel/claim"' in html
    assert 'name="hp_field"' in html
    assert 'data-affiliate-disclosure="true"' in html
    lowered = html.lower()
    assert "affiliate" in lowered
    assert "testimonial" not in lowered
    assert "customers served" not in lowered
    assert "$" not in html or "commission" in lowered
    assert "14-day" in lowered or "14 day" in lowered
    assert "missed-call" in lowered or "missed call" in lowered


def test_free_setup_redirects_to_offer_page(client):
    res = client.get("/free-setup", follow_redirects=False)
    assert res.status_code == 302
    assert res.headers["location"].endswith("/offer/highlevel")


def test_claim_json_creates_lead(client, settings):
    res = client.post("/offer/highlevel/claim", json=VALID_LEAD)
    assert res.status_code == 201
    body = res.json()
    assert body["ok"] is True
    lead = body["lead"]
    assert lead["name"] == "Alex Rivera"
    assert lead["business_name"] == "Rivera HVAC"
    assert lead["email"] == "alex@rivera-hvac.test"
    assert lead["offer_slug"] == "highlevel"
    assert lead["status"] == "new"
    assert int(lead["highlevel_signup_confirmed"]) == 1
    assert _lead_count(settings) == 1


def test_claim_form_urlencoded_creates_lead_and_returns_html(client, settings):
    res = client.post(
        "/offer/highlevel/claim",
        data={
            "name": "Sam Patel",
            "business_name": "Patel Plumbing",
            "trade": "plumbing",
            "email": "sam@patel-plumbing.test",
            "phone": "702-555-0199",
            "highlevel_signup_confirmed": "1",
            "notes": "Need booking link",
            "hp_field": "",
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert res.status_code == 201
    assert "text/html" in res.headers["content-type"]
    assert "received" in res.text.lower() or "thank" in res.text.lower()
    assert _lead_count(settings) == 1


def test_claim_rejects_invalid_required_fields(client, settings):
    missing = client.post(
        "/offer/highlevel/claim",
        json={"name": "Alex", "business_name": "Rivera HVAC"},
    )
    assert missing.status_code == 422

    bad_email = client.post(
        "/offer/highlevel/claim",
        json={**VALID_LEAD, "email": "not-an-email"},
    )
    assert bad_email.status_code == 422

    blank_name = client.post(
        "/offer/highlevel/claim",
        json={**VALID_LEAD, "name": "  "},
    )
    assert blank_name.status_code == 422
    assert _lead_count(settings) == 0


def test_claim_malformed_json_returns_400(client, settings):
    res = client.post(
        "/offer/highlevel/claim",
        content=b"{not-json",
        headers={"Content-Type": "application/json"},
    )
    assert res.status_code == 400
    assert _lead_count(settings) == 0


def test_claim_honeypot_is_dropped_without_saving(client, settings):
    json_res = client.post(
        "/offer/highlevel/claim",
        json={**VALID_LEAD, "hp_field": "https://spam.example"},
    )
    assert json_res.status_code == 201
    assert json_res.json().get("ok") is True
    assert _lead_count(settings) == 0

    form_res = client.post(
        "/offer/highlevel/claim",
        data={**{k: str(v) for k, v in VALID_LEAD.items()}, "hp_field": "bot"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert form_res.status_code == 201
    assert _lead_count(settings) == 0


def test_claim_rejects_oversized_body(client, settings):
    huge = {**VALID_LEAD, "notes": "x" * 20000}
    res = client.post("/offer/highlevel/claim", json=huge)
    assert res.status_code == 413
    assert _lead_count(settings) == 0


def test_admin_offer_lead_routes_require_auth(client, auth_headers):
    assert client.get("/api/affiliate/offer-leads").status_code in (401, 403)
    assert client.patch("/api/affiliate/offer-leads/1", json={"status": "contacted"}).status_code in (401, 403)
    bad = client.get("/api/affiliate/offer-leads", headers={"Authorization": "Bearer wrong-token"})
    assert bad.status_code in (401, 403)
    ok = client.get("/api/affiliate/offer-leads", headers=auth_headers)
    assert ok.status_code == 200


def test_admin_lists_leads_newest_first_with_counts(client, auth_headers):
    first = client.post("/offer/highlevel/claim", json=VALID_LEAD).json()["lead"]
    second = client.post(
        "/offer/highlevel/claim",
        json={**VALID_LEAD, "name": "Jordan Lee", "email": "jordan@lee-electric.test", "business_name": "Lee Electric"},
    ).json()["lead"]
    listed = client.get("/api/affiliate/offer-leads", headers=auth_headers)
    assert listed.status_code == 200
    body = listed.json()
    assert body["count"] == 2
    assert body["counts"]["total"] == 2
    assert body["counts"]["new"] == 2
    ids = [row["id"] for row in body["leads"]]
    assert ids == [second["id"], first["id"]]


def test_admin_patch_updates_status_and_notes(client, auth_headers):
    lead_id = client.post("/offer/highlevel/claim", json=VALID_LEAD).json()["lead"]["id"]
    patched = client.patch(
        f"/api/affiliate/offer-leads/{lead_id}",
        json={"status": "scheduled", "notes": "Setup call Tuesday"},
        headers=auth_headers,
    )
    assert patched.status_code == 200
    lead = patched.json()["lead"]
    assert lead["status"] == "scheduled"
    assert lead["notes"] == "Setup call Tuesday"

    bad_status = client.patch(
        f"/api/affiliate/offer-leads/{lead_id}",
        json={"status": "won"},
        headers=auth_headers,
    )
    assert bad_status.status_code == 400

    missing = client.patch(
        "/api/affiliate/offer-leads/9999",
        json={"status": "contacted"},
        headers=auth_headers,
    )
    assert missing.status_code == 404

    listed = client.get("/api/affiliate/offer-leads", headers=auth_headers).json()
    assert listed["counts"]["scheduled"] == 1
    assert listed["counts"]["new"] == 0


def test_overview_includes_offer_leads_count(client, auth_headers):
    before = client.get("/api/overview", headers=auth_headers).json()
    assert before["offer_leads_count"] == 0
    assert before["modules"]["affiliate"]["offer_leads_count"] == 0
    client.post("/offer/highlevel/claim", json=VALID_LEAD)
    after = client.get("/api/overview", headers=auth_headers).json()
    assert after["offer_leads_count"] == 1
    assert after["modules"]["affiliate"]["offer_leads_count"] == 1


def test_console_has_offer_leads_section(client):
    html = client.get("/console").text
    assert "Offer Leads" in html
    assert "/api/affiliate/offer-leads" in html
    assert "offer-lead-status-" in html or "offerLeadStatus" in html or "saveOfferLead" in html

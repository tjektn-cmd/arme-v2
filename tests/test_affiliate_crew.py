"""Tests for the Affiliate module and the lightweight Virtual-Company Crew."""

from __future__ import annotations

from arme_v2.db import Database


def _configure(client, headers, slugs):
    for s in slugs:
        r = client.patch(
            f"/api/affiliate/links/{s}",
            json={"destination_url": f"https://partner.example.test/{s}?ref=thomas"},
            headers=headers,
        )
        assert r.status_code == 200, r.text


def _set_guide_html(settings, slug, new_html):
    db = Database(settings.db_path)
    with db.session() as conn:
        conn.execute(
            "UPDATE affiliate_guides SET html_content = ?, red_team_passed = 0, red_team_notes = '' WHERE slug = ?",
            (new_html, slug),
        )


# ---------------------------------------------------------------- programs/links
def test_starter_catalog_seeded_as_unconfigured_drafts(client, auth_headers):
    assert client.get("/api/affiliate/programs").status_code == 401
    progs = client.get("/api/affiliate/programs", headers=auth_headers).json()["programs"]
    assert len(progs) == 8
    assert all(p["status"] == "draft" for p in progs)
    assert {p["name"] for p in progs} >= {"Jobber", "Housecall Pro", "FreshBooks", "Square", "HubSpot", "Pipedrive"}
    links = client.get("/api/affiliate/links", headers=auth_headers).json()["links"]
    assert len(links) == 8
    for link in links:
        assert link["destination_url"] == "unconfigured"
        assert link["is_configured"] is False
        assert link["click_count"] == 0
    # idempotent
    again = client.post("/api/affiliate/seed", headers=auth_headers).json()
    assert again["created_programs"] == 0 and again["created_links"] == 0


def test_program_and_link_crud(client, auth_headers):
    created = client.post(
        "/api/affiliate/programs",
        json={"name": "Example Trade App", "category": "Field-service management", "target_trade": "plumbers",
              "signup_url": "https://example.test/affiliates"},
        headers=auth_headers,
    )
    assert created.status_code == 200
    pid = created.json()["program"]["id"]
    assert created.json()["program"]["status"] == "draft"

    dup = client.post("/api/affiliate/programs", json={"name": "Example Trade App"}, headers=auth_headers)
    assert dup.status_code == 400

    upd = client.patch(f"/api/affiliate/programs/{pid}", json={"status": "active"}, headers=auth_headers)
    assert upd.status_code == 200 and upd.json()["program"]["status"] == "active"
    bad = client.patch(f"/api/affiliate/programs/{pid}", json={"status": "live"}, headers=auth_headers)
    assert bad.status_code == 400
    assert client.patch("/api/affiliate/programs/9999", json={"status": "active"}, headers=auth_headers).status_code == 404

    link = client.post(
        "/api/affiliate/links", json={"slug": "example-app", "program_id": pid, "label": "Example"}, headers=auth_headers
    )
    assert link.status_code == 200
    assert link.json()["link"]["is_configured"] is False
    assert link.json()["link"]["destination_url"] == "unconfigured"

    assert client.post("/api/affiliate/links", json={"slug": "Bad Slug!"}, headers=auth_headers).status_code == 400
    assert client.post("/api/affiliate/links", json={"slug": "example-app"}, headers=auth_headers).status_code == 400
    assert client.post("/api/affiliate/links", json={"slug": "orphan", "program_id": 9999}, headers=auth_headers).status_code == 404

    conf = client.patch(
        "/api/affiliate/links/example-app",
        json={"destination_url": "https://example.test/go?aff=abc", "label": "Example App"},
        headers=auth_headers,
    )
    assert conf.status_code == 200
    assert conf.json()["link"]["is_configured"] is True
    assert conf.json()["link"]["label"] == "Example App"

    for bad_url in ["javascript:alert(1)", "ftp://example.test/x", "not a url", "/relative"]:
        r = client.patch("/api/affiliate/links/example-app", json={"destination_url": bad_url}, headers=auth_headers)
        assert r.status_code == 400, bad_url

    reset = client.patch("/api/affiliate/links/example-app", json={"destination_url": ""}, headers=auth_headers)
    assert reset.status_code == 200 and reset.json()["link"]["is_configured"] is False
    assert client.patch("/api/affiliate/links/missing", json={"label": "x"}, headers=auth_headers).status_code == 404

    assert client.post("/api/affiliate/links", json={"slug": "noauth"}).status_code == 401


# ------------------------------------------------------------------------ /go
def test_go_redirect_logs_click_and_counts(client, auth_headers):
    _configure(client, auth_headers, ["jobber"])
    r = client.get(
        "/go/jobber?utm_source=newsletter&utm_campaign=winter",
        headers={"referer": "https://blog.example.test/hvac", "user-agent": "pytest-agent"},
        follow_redirects=False,
    )
    assert r.status_code == 302
    assert r.headers["location"] == "https://partner.example.test/jobber?ref=thomas"
    client.get("/go/jobber", follow_redirects=False)

    stats = client.get("/api/affiliate/analytics", headers=auth_headers).json()
    assert stats["total_clicks"] == 2
    jobber = next(l for l in stats["links"] if l["slug"] == "jobber")
    assert jobber["click_count"] == 2
    first = stats["recent_clicks"][-1]
    assert first["utm_source"] == "newsletter"
    assert first["utm_campaign"] == "winter"
    assert first["referrer"] == "https://blog.example.test/hvac"
    assert first["user_agent"] == "pytest-agent"
    assert any(s["utm_source"] == "newsletter" and s["clicks"] == 1 for s in stats["by_utm_source"])


def test_go_rejects_unconfigured_unknown_and_unsafe(client, auth_headers, settings):
    r = client.get("/go/square", follow_redirects=False)
    assert r.status_code == 400
    assert "not configured" in r.json()["detail"]
    assert client.get("/go/does-not-exist", follow_redirects=False).status_code == 404

    # Tampered destination stored directly in DB must still be refused.
    _configure(client, auth_headers, ["hubspot"])
    db = Database(settings.db_path)
    with db.session() as conn:
        conn.execute("UPDATE affiliate_links SET destination_url = 'javascript:alert(1)' WHERE slug = 'hubspot'")
    assert client.get("/go/hubspot", follow_redirects=False).status_code == 400

    stats = client.get("/api/affiliate/analytics", headers=auth_headers).json()
    assert stats["total_clicks"] == 0


# ---------------------------------------------------------------- strategist
def test_strategist_generates_escaped_disclosed_guide(client, auth_headers):
    r = client.post("/api/crew/strategist/generate", json={"trade": "barbershop"}, headers=auth_headers)
    assert r.status_code == 200
    guide = r.json()["guide"]
    assert guide["status"] == "draft"
    assert guide["trade_niche"] == "barbershop"
    assert guide["red_team_passed"] is False
    body = guide["html_content"]
    assert "Affiliate disclosure" in body and "data-affiliate-disclosure" in body
    assert "<th>Pros</th>" in body and "<th>Cons</th>" in body
    assert 'href="/go/square"' in body
    assert r.json()["rationale"]["generator"] == "template"

    # Untrusted trade text is escaped, never injected.
    evil = client.post(
        "/api/crew/strategist/generate", json={"trade": "<script>alert(1)</script>"}, headers=auth_headers
    ).json()["guide"]
    assert "<script>" not in evil["html_content"]
    assert evil["trade_niche"] == "script-alert-1-script"

    guides = client.get("/api/affiliate/guides", headers=auth_headers).json()["guides"]
    assert len(guides) == 2
    detail = client.get(f"/api/affiliate/guides/{guide['slug']}", headers=auth_headers).json()["guide"]
    assert detail["html_content"] == body
    assert client.get("/api/affiliate/guides/nope", headers=auth_headers).status_code == 404

    cortex = client.get("/api/crew/cortex", params={"role": "strategist"}, headers=auth_headers).json()["entries"]
    assert len(cortex) == 2
    assert all(e["outcome"] == "draft_created" for e in cortex)

    # Drafts are never public.
    assert client.get(f"/guides/{guide['slug']}").status_code == 404


# ------------------------------------------------------------------ red team
def test_red_team_passes_when_links_configured(client, auth_headers):
    _configure(client, auth_headers, ["jobber", "housecall-pro", "freshbooks", "quickbooks"])
    slug = client.post("/api/crew/strategist/generate", json={"trade": "hvac"}, headers=auth_headers).json()["guide"]["slug"]
    audit = client.post(f"/api/crew/red-team/{slug}", headers=auth_headers).json()
    assert audit["passed"] is True
    assert all(c["passed"] for c in audit["checks"].values())
    assert audit["guide"]["red_team_passed"] is True
    rt = client.get("/api/crew/cortex", params={"role": "red_team"}, headers=auth_headers).json()["entries"]
    assert rt[0]["outcome"] == "pass" and rt[0]["topic"] == f"guide:{slug}"


def test_red_team_blocks_unconfigured_links(client, auth_headers):
    slug = client.post("/api/crew/strategist/generate", json={"trade": "plumbing"}, headers=auth_headers).json()["guide"]["slug"]
    audit = client.post(f"/api/crew/red-team/{slug}", headers=auth_headers).json()
    assert audit["passed"] is False
    assert audit["checks"]["valid_internal_links"]["passed"] is False
    assert "unconfigured" in audit["checks"]["valid_internal_links"]["detail"]
    blocked = client.post(f"/api/crew/guides/{slug}/submit", headers=auth_headers)
    assert blocked.status_code == 409


def test_red_team_blocks_missing_ftc_disclosure(client, auth_headers, settings):
    _configure(client, auth_headers, ["jobber", "housecall-pro", "freshbooks", "quickbooks"])
    guide = client.post("/api/crew/strategist/generate", json={"trade": "hvac"}, headers=auth_headers).json()["guide"]
    stripped = guide["html_content"].replace("data-affiliate-disclosure", "data-removed").replace(
        "Affiliate disclosure", "Note"
    ).replace("affiliate links", "links").replace("may earn a commission", "may benefit")
    _set_guide_html(settings, guide["slug"], stripped)
    audit = client.post(f"/api/crew/red-team/{guide['slug']}", headers=auth_headers).json()
    assert audit["passed"] is False
    assert audit["checks"]["ftc_disclosure"]["passed"] is False
    assert client.post(f"/api/crew/guides/{guide['slug']}/submit", headers=auth_headers).status_code == 409
    rt = client.get("/api/crew/cortex", params={"role": "red_team"}, headers=auth_headers).json()["entries"]
    assert rt[0]["outcome"] == "fail"


def test_red_team_blocks_hype_unsafe_html_and_unknown_links(client, auth_headers, settings):
    _configure(client, auth_headers, ["jobber", "housecall-pro", "freshbooks", "quickbooks"])

    g1 = client.post("/api/crew/strategist/generate", json={"trade": "hvac"}, headers=auth_headers).json()["guide"]
    _set_guide_html(settings, g1["slug"], g1["html_content"].replace("</main>", "<p>Guaranteed income if you sign up!</p></main>"))
    a1 = client.post(f"/api/crew/red-team/{g1['slug']}", headers=auth_headers).json()
    assert a1["passed"] is False and a1["checks"]["no_hype_or_income_claims"]["passed"] is False

    g2 = client.post("/api/crew/strategist/generate", json={"trade": "hvac"}, headers=auth_headers).json()["guide"]
    _set_guide_html(
        settings, g2["slug"], g2["html_content"].replace("</main>", '<script>alert(1)</script><a href="javascript:alert(2)">x</a></main>')
    )
    a2 = client.post(f"/api/crew/red-team/{g2['slug']}", headers=auth_headers).json()
    assert a2["passed"] is False and a2["checks"]["html_safety"]["passed"] is False

    g3 = client.post("/api/crew/strategist/generate", json={"trade": "hvac"}, headers=auth_headers).json()["guide"]
    _set_guide_html(settings, g3["slug"], g3["html_content"].replace('href="/go/jobber"', 'href="/go/ghost-program"'))
    a3 = client.post(f"/api/crew/red-team/{g3['slug']}", headers=auth_headers).json()
    assert a3["passed"] is False and "ghost-program" in a3["checks"]["valid_internal_links"]["detail"]

    assert client.post("/api/crew/red-team/missing-guide", headers=auth_headers).status_code == 404


# ------------------------------------------------------- governance -> publish
def test_crew_loop_governance_approval_publishes_guide(client, auth_headers):
    _configure(client, auth_headers, ["square", "hubspot", "freshbooks", "highlevel"])
    run = client.post("/api/crew/run", json={"trade": "barbershop"}, headers=auth_headers)
    assert run.status_code == 200
    body = run.json()
    slug = body["guide"]["slug"]
    assert body["red_team"]["passed"] is True
    assert body["guide"]["status"] == "pending_approval"
    approval = body["approval"]
    assert approval["action_type"] == "publish_affiliate_guide"
    assert approval["status"] == "pending"

    # Not live before approval
    assert client.get(f"/guides/{slug}").status_code == 404

    decided = client.post(f"/api/approvals/{approval['id']}/approve", json={"note": "ok"}, headers=auth_headers).json()
    assert decided["approval"]["status"] == "executed"

    page = client.get(f"/guides/{slug}")
    assert page.status_code == 200
    assert "Affiliate disclosure" in page.text
    assert 'href="/go/square"' in page.text
    assert "Content-Security-Policy" in page.headers

    listed = client.get("/api/affiliate/guides", headers=auth_headers).json()["guides"]
    published = next(g for g in listed if g["slug"] == slug)
    assert published["status"] == "published" and published["published_at"]

    # Click from the published guide is tracked
    assert client.get("/go/square?utm_source=guide", follow_redirects=False).status_code == 302
    assert client.get("/api/affiliate/analytics", headers=auth_headers).json()["total_clicks"] == 1

    entries = client.get("/api/crew/cortex", params={"topic": f"guide:{slug}"}, headers=auth_headers).json()["entries"]
    roles = [(e["role"], e["outcome"]) for e in entries]
    assert ("strategist", "draft_created") in roles
    assert ("red_team", "pass") in roles
    assert ("governance", "pending_approval") in roles
    assert ("governance", "published") in roles

    # Re-running creates a new draft slug rather than overwriting the live guide
    again = client.post("/api/crew/run", json={"trade": "barbershop"}, headers=auth_headers).json()
    assert again["guide"]["slug"] != slug
    assert client.get(f"/guides/{slug}").status_code == 200


def test_crew_loop_stops_at_red_team_when_unconfigured(client, auth_headers):
    body = client.post("/api/crew/run", json={"trade": "auto-repair"}, headers=auth_headers).json()
    assert body["red_team"]["passed"] is False
    assert body["approval"] is None
    assert body["guide"]["status"] == "draft"
    pending = client.get("/api/approvals", params={"status": "pending"}, headers=auth_headers).json()["approvals"]
    assert not any(a["action_type"] == "publish_affiliate_guide" for a in pending)


def test_rejected_publish_keeps_guide_private(client, auth_headers):
    _configure(client, auth_headers, ["jobber", "housecall-pro", "freshbooks", "quickbooks"])
    body = client.post("/api/crew/run", json={"trade": "plumbing"}, headers=auth_headers).json()
    slug = body["guide"]["slug"]
    rej = client.post(f"/api/approvals/{body['approval']['id']}/reject", json={"note": "no"}, headers=auth_headers)
    assert rej.json()["approval"]["status"] == "rejected"
    assert client.get(f"/guides/{slug}").status_code == 404


def test_overview_includes_affiliate_and_crew(client, auth_headers):
    ov = client.get("/api/overview", headers=auth_headers).json()
    assert ov["modules"]["affiliate"]["programs_total"] == 8
    assert ov["modules"]["crew"]["roles"] == ["cortex", "strategist", "red_team", "governance"]
    console = client.get("/console")
    assert console.status_code == 200 and "Affiliate &amp; Crew" in console.text

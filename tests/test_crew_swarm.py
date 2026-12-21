"""Tests for the multi-agent research swarm wired into the ARME v2 Crew module.

Covers: plan persisted before workers run, 3 parallel scoped workers writing JSON artifacts
and returning compact path handoffs, Strategist synthesis from artifact files, Red Team
citation/claim verification, auth on the plan endpoints, and end-to-end /api/crew/run with
use_swarm=true (template fallback and mocked LLM). No real API key or network is used.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from arme_v2.db import Database
from arme_v2.main import create_app
from arme_v2.modules import crew as crew_module
from arme_v2.modules import llm as llm_module
from arme_v2.modules.crew import SWARM_WORKER_ROLES, CrewService

FAKE_KEY = "fake-test-key-not-a-real-secret-000"
HVAC_SLUGS = ["jobber", "housecall-pro", "freshbooks", "quickbooks"]
HANDOFF_KEYS = {"role", "artifact_id", "file_path", "summary_line", "generation_mode", "claim_count"}


def _configure(client, headers, slugs=HVAC_SLUGS):
    for s in slugs:
        r = client.patch(
            f"/api/affiliate/links/{s}",
            json={"destination_url": f"https://partner.example.test/{s}?ref=thomas"},
            headers=headers,
        )
        assert r.status_code == 200, r.text


def _rows(settings, sql, params=()):
    conn = sqlite3.connect(str(settings.db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _set_guide_html(settings, slug, new_html):
    db = Database(settings.db_path)
    with db.session() as conn:
        conn.execute("UPDATE affiliate_guides SET html_content = ? WHERE slug = ?", (new_html, slug))


def _swarm_run(client, headers, trade="hvac"):
    r = client.post("/api/crew/run", json={"trade": trade, "use_swarm": True}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def _artifact_dir(settings, plan_id) -> Path:
    return Path(settings.db_path).parent / "artifacts" / plan_id


# ------------------------------------------------------------------ schema
def test_swarm_tables_created_by_safe_migration(settings):
    db = Database(settings.db_path)
    Database(settings.db_path)  # re-running migrations is a no-op
    with db.session() as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        plan_cols = {r[1] for r in conn.execute("PRAGMA table_info(crew_research_plans)")}
        art_cols = {r[1] for r in conn.execute("PRAGMA table_info(crew_research_artifacts)")}
        idx = {r[1] for r in conn.execute("PRAGMA index_list(crew_research_artifacts)")}
    assert {"crew_research_plans", "crew_research_artifacts"} <= tables
    assert {"id", "trade_niche", "objective", "briefs_json", "status", "guide_slug", "created_at", "updated_at"} <= plan_cols
    assert {"id", "plan_id", "worker_role", "file_path", "sha256", "generation_mode", "claim_count",
            "summary_line", "created_at"} <= art_cols
    assert "idx_crew_research_artifacts_plan" in idx


# --------------------------------------------------- step 1: plan persisted first
def test_plan_is_persisted_before_workers_execute(client, auth_headers, settings, monkeypatch):
    seen = {}
    original = CrewService.run_parallel_workers

    def spy(self, plan_id, *args, **kwargs):
        plans = _rows(settings, "SELECT * FROM crew_research_plans WHERE id = ?", (plan_id,))
        arts = _rows(settings, "SELECT * FROM crew_research_artifacts WHERE plan_id = ?", (plan_id,))
        seen["plan"] = plans
        seen["artifacts_before"] = arts
        seen["files_before"] = list(_artifact_dir(settings, plan_id).glob("*.json")) if _artifact_dir(settings, plan_id).exists() else []
        return original(self, plan_id, *args, **kwargs)

    monkeypatch.setattr(CrewService, "run_parallel_workers", spy)
    body = _swarm_run(client, auth_headers)
    assert len(seen["plan"]) == 1
    plan = seen["plan"][0]
    assert plan["id"].startswith("plan_")
    assert plan["status"] == "planned"
    assert plan["trade_niche"] == "hvac"
    assert seen["artifacts_before"] == []
    assert seen["files_before"] == []
    briefs = json.loads(plan["briefs_json"])
    assert [b["role"] for b in briefs] == list(SWARM_WORKER_ROLES)
    for b in briefs:
        assert {"role", "objective", "output_format", "allowed_tools", "do_not_cover"} <= set(b)
        assert b["do_not_cover"]
    assert briefs[0]["do_not_cover"] == ["customer pain points", "switching friction", "head-to-head winner rankings"]
    assert briefs[1]["do_not_cover"] == ["pricing tables", "vendor feature checklists", "head-to-head winner rankings"]
    assert briefs[2]["do_not_cover"] == ["raw pricing breakdowns", "step-by-step setup instructions", "customer pain points"]
    assert body["research_plan"]["plan_id"] == plan["id"]


# ----------------------------------------------- step 2: parallel workers
def test_three_workers_run_in_parallel_with_scoped_briefs_and_compact_handoffs(
    client, auth_headers, settings, monkeypatch
):
    barrier = threading.Barrier(3, timeout=10)
    received: dict[str, dict] = {}
    threads: set[int] = set()
    original = CrewService._run_worker

    def wrapped(self, plan_id, brief, *args, **kwargs):
        received[brief["role"]] = json.loads(json.dumps(brief))
        threads.add(threading.get_ident())
        barrier.wait()  # only passes if all 3 workers are running at the same time
        return original(self, plan_id, brief, *args, **kwargs)

    monkeypatch.setattr(CrewService, "_run_worker", wrapped)
    executors = []
    real_pool = crew_module.ThreadPoolExecutor

    def pool_spy(*args, **kwargs):
        executors.append(kwargs.get("max_workers", args[0] if args else None))
        return real_pool(*args, **kwargs)

    monkeypatch.setattr(crew_module, "ThreadPoolExecutor", pool_spy)

    body = _swarm_run(client, auth_headers)
    assert not barrier.broken
    assert len(threads) == 3
    assert 3 in executors

    assert set(received) == set(SWARM_WORKER_ROLES)
    dnc = [tuple(received[r]["do_not_cover"]) for r in SWARM_WORKER_ROLES]
    assert len(set(dnc)) == 3  # distinct do_not_cover lists

    plan_id = body["research_plan"]["plan_id"]
    workers = body["research_plan"]["workers"]
    assert [w["role"] for w in workers] == list(SWARM_WORKER_ROLES)
    adir = _artifact_dir(settings, plan_id)
    assert adir.is_dir()
    assert str(adir).startswith(str(settings.data_dir)) or Path(settings.db_path).parent == adir.parent.parent
    for w in workers:
        assert set(w) == HANDOFF_KEYS  # compact handoff only, no raw findings
        path = Path(w["file_path"])
        assert path == adir / f"{w['role']}.json"
        assert path.is_file()
        payload = json.loads(path.read_text())
        assert payload["worker_role"] == w["role"]
        assert payload["brief"]["do_not_cover"] == received[w["role"]]["do_not_cover"]
        assert len(payload["claims"]) == w["claim_count"] > 0
        for c in payload["claims"]:
            assert {"claim_id", "statement", "category", "source_ref"} <= set(c)
            assert c["claim_id"].startswith(w["artifact_id"])
        assert w["generation_mode"] == "template"
        assert "$" not in json.dumps(payload["claims"])

    rows = _rows(settings, "SELECT * FROM crew_research_artifacts WHERE plan_id = ?", (plan_id,))
    assert len(rows) == 3
    for r in rows:
        assert r["sha256"] == hashlib.sha256(Path(r["file_path"]).read_bytes()).hexdigest()
        assert r["id"].startswith("art_")


# -------------------------------------- step 3/4: synthesis + citation pass
def test_swarm_run_synthesizes_from_artifacts_and_passes_citation_check(client, auth_headers, settings):
    _configure(client, auth_headers)
    body = _swarm_run(client, auth_headers)
    # existing response keys preserved
    assert {"guide", "strategist", "red_team", "approval", "next_step"} <= set(body)
    plan_id = body["research_plan"]["plan_id"]
    html = body["guide"]["html_content"]
    assert f'data-research-plan="{plan_id}"' in html
    assert "data-source-artifacts=" in html
    for w in body["research_plan"]["workers"]:
        assert f"[src:{w['artifact_id']}]" in html
    assert body["strategist"]["research_plan_id"] == plan_id
    assert body["strategist"]["artifact_paths"] == [w["file_path"] for w in body["research_plan"]["workers"]]
    assert "Affiliate disclosure" in html
    cv = body["red_team"]["checks"]["citation_verification"]
    assert cv["passed"] is True, cv
    assert cv["artifacts_verified"] == 3
    assert body["red_team"]["passed"] is True
    assert body["research_plan"]["status"] == "verified"
    assert body["approval"] is not None

    plan = client.get(f"/api/crew/plans/{plan_id}", headers=auth_headers).json()["plan"]
    assert plan["guide_slug"] == body["guide"]["slug"]
    assert plan["status"] == "verified"


def test_guides_without_plan_skip_citation_check(client, auth_headers):
    _configure(client, auth_headers)
    slug = client.post("/api/crew/strategist/generate", json={"trade": "hvac"}, headers=auth_headers).json()["guide"]["slug"]
    audit = client.post(f"/api/crew/red-team/{slug}", headers=auth_headers).json()
    assert "citation_verification" not in audit["checks"]
    assert audit["passed"] is True
    legacy = client.post("/api/crew/run", json={"trade": "hvac", "use_swarm": False}, headers=auth_headers).json()
    assert "research_plan" not in legacy
    assert "citation_verification" not in legacy["red_team"]["checks"]


def _reaudit(client, headers, slug):
    return client.post(f"/api/crew/red-team/{slug}", headers=headers).json()


def test_citation_check_fails_when_artifact_missing(client, auth_headers, settings):
    _configure(client, auth_headers)
    body = _swarm_run(client, auth_headers)
    victim = Path(body["research_plan"]["workers"][1]["file_path"])
    victim.unlink()
    audit = _reaudit(client, auth_headers, body["guide"]["slug"])
    cv = audit["checks"]["citation_verification"]
    assert cv["passed"] is False and "missing" in cv["detail"]
    assert audit["passed"] is False


def test_citation_check_fails_when_artifact_tampered(client, auth_headers, settings):
    _configure(client, auth_headers)
    body = _swarm_run(client, auth_headers)
    victim = Path(body["research_plan"]["workers"][0]["file_path"])
    data = json.loads(victim.read_text())
    data["claims"][0]["statement"] = "Jobber costs $9 per month."
    victim.write_text(json.dumps(data))
    audit = _reaudit(client, auth_headers, body["guide"]["slug"])
    cv = audit["checks"]["citation_verification"]
    assert cv["passed"] is False and "SHA-256" in cv["detail"]
    assert audit["passed"] is False
    assert client.post(f"/api/crew/guides/{body['guide']['slug']}/submit", headers=auth_headers).status_code == 409


def test_citation_check_fails_on_unknown_citation_id(client, auth_headers, settings):
    _configure(client, auth_headers)
    body = _swarm_run(client, auth_headers)
    slug = body["guide"]["slug"]
    html = body["guide"]["html_content"].replace("</main>", "<p>Extra note [src:art_deadbeefdeadbeef]</p></main>")
    _set_guide_html(settings, slug, html)
    audit = _reaudit(client, auth_headers, slug)
    cv = audit["checks"]["citation_verification"]
    assert cv["passed"] is False and "art_deadbeefdeadbeef" in cv["detail"]
    assert audit["passed"] is False


def test_citation_check_fails_on_ungrounded_dollar_or_percent_claim(client, auth_headers, settings):
    _configure(client, auth_headers)
    body = _swarm_run(client, auth_headers)
    slug = body["guide"]["slug"]
    html = body["guide"]["html_content"].replace("</main>", "<p>Jobber starts at $49.99 per month.</p></main>")
    _set_guide_html(settings, slug, html)
    cv = _reaudit(client, auth_headers, slug)["checks"]["citation_verification"]
    assert cv["passed"] is False and "ungrounded" in cv["detail"] and "$49.99" in cv["detail"]

    html = body["guide"]["html_content"].replace("</main>", "<p>Shops save 37% on admin time.</p></main>")
    _set_guide_html(settings, slug, html)
    cv = _reaudit(client, auth_headers, slug)["checks"]["citation_verification"]
    assert cv["passed"] is False and "37%" in cv["detail"]


def test_citation_check_fails_on_fabricated_proof_phrase(client, auth_headers, settings):
    _configure(client, auth_headers)
    body = _swarm_run(client, auth_headers)
    slug = body["guide"]["slug"]
    html = body["guide"]["html_content"].replace("</main>", "<p>Customers say it changed everything.</p></main>")
    _set_guide_html(settings, slug, html)
    cv = _reaudit(client, auth_headers, slug)["checks"]["citation_verification"]
    assert cv["passed"] is False and "fabricated proof" in cv["detail"]


def test_citation_check_allows_catalog_grounded_numbers(client, auth_headers, settings):
    _configure(client, auth_headers)
    body = _swarm_run(client, auth_headers)
    slug = body["guide"]["slug"]
    # 20% appears in Jobber's catalog commission summary, so it is grounded.
    html = body["guide"]["html_content"].replace("</main>", "<!-- catalog note: 20% --><p></p></main>")
    html = html.replace("<p></p></main>", "<p>Catalog partner terms mention 20%.</p></main>")
    _set_guide_html(settings, slug, html)
    cv = _reaudit(client, auth_headers, slug)["checks"]["citation_verification"]
    assert cv["passed"] is True, cv


# ------------------------------------------------------------------ API auth
def test_plan_endpoints_require_auth(client, auth_headers):
    body = _swarm_run(client, auth_headers)
    plan_id = body["research_plan"]["plan_id"]
    assert client.get("/api/crew/plans").status_code == 401
    assert client.get(f"/api/crew/plans/{plan_id}").status_code == 401
    bad = {"Authorization": "Bearer wrong-token"}
    assert client.get("/api/crew/plans", headers=bad).status_code == 403
    assert client.get(f"/api/crew/plans/{plan_id}", headers=bad).status_code == 403
    assert client.post("/api/crew/run", json={"trade": "hvac", "use_swarm": True}).status_code == 401


def test_plan_list_and_detail(client, auth_headers):
    ids = [_swarm_run(client, auth_headers, t)["research_plan"]["plan_id"] for t in ("hvac", "plumbing")]
    listing = client.get("/api/crew/plans", headers=auth_headers).json()
    assert listing["count"] == 2 and listing["returned"] == 2
    assert {p["id"] for p in listing["plans"]} == set(ids)
    assert all(p["artifact_count"] == 3 for p in listing["plans"])
    detail = client.get(f"/api/crew/plans/{ids[0]}", headers=auth_headers).json()["plan"]
    assert detail["id"] == ids[0]
    assert len(detail["briefs"]) == 3 and all(b["do_not_cover"] for b in detail["briefs"])
    assert len(detail["workers"]) == 3
    assert all(Path(w["file_path"]).is_file() for w in detail["workers"])
    assert client.get("/api/crew/plans/plan_missing", headers=auth_headers).status_code == 404
    ov = client.get("/api/overview", headers=auth_headers).json()
    assert ov["modules"]["crew"]["crew_research_plans_count"] == 2


def test_default_run_without_llm_uses_swarm(client, auth_headers):
    body = client.post("/api/crew/run", json={"trade": "hvac"}, headers=auth_headers).json()
    assert body["use_swarm"] is True
    assert body["research_plan"]["plan_id"].startswith("plan_")
    assert "citation_verification" in body["red_team"]["checks"]


# ------------------------------------------------------------- mocked LLM
def _gemini_response(text):
    return httpx.Response(
        200,
        json={
            "steps": [{"type": "model_output", "content": [{"type": "text", "text": text}]}],
            "usage": {"total_input_tokens": 900, "total_output_tokens": 700},
        },
    )


def _guide_html():
    rows = "".join(
        f'<tr><td><strong>{s}</strong></td><td>Trades</td><td>Scheduling</td><td>Subscription</td>'
        f'<td><a class="btn" href="/go/{s}" rel="sponsored nofollow noopener">Visit {s}</a></td></tr>'
        for s in HVAC_SLUGS
    )
    return (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8"><title>Guide</title></head><body>'
        f'<div class="disclosure" data-affiliate-disclosure="true">{crew_module.FTC_DISCLOSURE_TEXT}</div>'
        "<main><h1>Software comparison for HVAC companies</h1><h2>Comparison</h2><table><thead><tr>"
        f"<th>Software</th><th>Good fit for</th><th>Pros</th><th>Cons</th><th>Link</th></tr></thead><tbody>{rows}"
        "</tbody></table><footer>Independent comparison.</footer></main></body></html>"
    )


def _llm_client(monkeypatch, settings, responder, **overrides):
    requests: list[httpx.Request] = []

    def handler(request):
        requests.append(request)
        return responder(request)

    monkeypatch.setattr(llm_module, "_default_transport", lambda: httpx.MockTransport(handler))
    cfg = replace(settings, llm_api_key=FAKE_KEY, **overrides)
    return cfg, TestClient(create_app(cfg)), requests


def _is_worker_request(req: httpx.Request) -> bool:
    return "research worker" in req.content.decode("utf-8", errors="replace")


def test_swarm_run_with_mocked_llm_workers(monkeypatch, settings):
    worker_prompts: list[str] = []

    def responder(req):
        text = req.content.decode()
        if _is_worker_request(req):
            worker_prompts.append(text)
            findings = {
                "summary_line": "Catalog-grounded findings for HVAC companies.",
                "claims": [
                    {"statement": "Dispatching and scheduling for multiple technicians matters for HVAC teams.",
                     "category": "ops", "source_ref": "trade_profile:hvac"},
                    {"statement": "Jobber is listed under Field-service management.",
                     "category": "scope", "source_ref": "catalog:jobber"},
                    # invented price and fake proof must be dropped before saving
                    {"statement": "Jobber costs $31 per month.", "category": "pricing", "source_ref": "made-up"},
                    {"statement": "Customers say it is great.", "category": "proof", "source_ref": "made-up"},
                ],
            }
            return _gemini_response("\x60\x60\x60json\n" + json.dumps(findings) + "\n\x60\x60\x60")
        return _gemini_response(_guide_html())

    cfg, tc, requests = _llm_client(monkeypatch, settings, responder)
    with tc as client:
        headers = {"Authorization": f"Bearer {cfg.api_token}"}
        _configure(client, headers)
        body = _swarm_run(client, headers)
        workers = body["research_plan"]["workers"]
        assert [w["generation_mode"] for w in workers] == ["llm", "llm", "llm"]
        assert all(w["claim_count"] == 2 for w in workers)
        for w in workers:
            saved = Path(w["file_path"]).read_text()
            assert "$31" not in saved and "Customers say" not in saved
        assert len(worker_prompts) == 3
        for role in SWARM_WORKER_ROLES:
            assert any(role in p and "do_not_cover" in p for p in worker_prompts)
        assert len(requests) == 4  # 3 workers + 1 strategist synthesis
        assert body["strategist"]["generator"] == "llm"
        assert body["red_team"]["checks"]["citation_verification"]["passed"] is True
        assert body["red_team"]["passed"] is True
        ledger = _rows(cfg, "SELECT * FROM spend_ledger WHERE module = 'llm'")
        assert len(ledger) == 4
        assert sum(1 for r in ledger if "swarm_worker" in r["description"]) == 3


def test_swarm_run_falls_back_when_llm_returns_garbage(monkeypatch, settings):
    def responder(req):
        if _is_worker_request(req):
            return _gemini_response("not json at all")
        return _gemini_response(_guide_html())

    cfg, tc, requests = _llm_client(monkeypatch, settings, responder)
    with tc as client:
        headers = {"Authorization": f"Bearer {cfg.api_token}"}
        _configure(client, headers)
        body = _swarm_run(client, headers)
        assert [w["generation_mode"] for w in body["research_plan"]["workers"]] == ["llm_fallback_template"] * 3
        assert body["red_team"]["checks"]["citation_verification"]["passed"] is True
        assert body["red_team"]["passed"] is True


def test_swarm_workers_respect_spend_cap(monkeypatch, settings):
    cfg, tc, requests = _llm_client(monkeypatch, settings, lambda req: _gemini_response(_guide_html()))
    with tc as client:
        headers = {"Authorization": f"Bearer {cfg.api_token}"}
        client.get("/api/overview", headers=headers)
        tc.app.state.gate.record_spend("test", "fill cap", cfg.daily_spend_cap_usd)
        body = _swarm_run(client, headers)
        assert requests == []
        assert [w["generation_mode"] for w in body["research_plan"]["workers"]] == ["llm_fallback_template"] * 3
        assert body["strategist"]["generation"] == "llm_fallback_template"
        assert _rows(cfg, "SELECT * FROM spend_ledger WHERE module = 'llm'") == []

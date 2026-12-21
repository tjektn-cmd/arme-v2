"""Tests for the zero-inventory Dropship Product & Margin Scout.

LLM provider calls are mocked with httpx.MockTransport; no real API key is used.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from arme_v2.db import Database
from arme_v2.main import create_app
from arme_v2.modules import llm as llm_module
from arme_v2.modules.dropship import score_product, shipping_note

FAKE_KEY = "fake-test-key-not-a-real-secret-000"

WINNER = {"unit_cost_usd": 8, "shipping_cost_usd": 4, "sale_price_usd": 49.99}


def _expected(d):
    unit = d.get("unit_cost_usd", 0.0)
    ship = d.get("shipping_cost_usd", 0.0)
    price = d["sale_price_usd"]
    fee = price * d.get("payment_fee_pct", 2.9) / 100 + d.get("payment_fee_fixed_usd", 0.30)
    ret = price * d.get("return_rate_pct", 5.0) / 100
    landed = unit + ship
    gross = price - landed - fee - ret
    net = gross - d.get("ad_cpa_usd", 12.0)
    return landed, fee, ret, gross, net, net / price * 100


# ------------------------------------------------------------ deterministic math
def test_score_winner_math():
    s = score_product(WINNER)
    landed, fee, ret, gross, net, margin = _expected(WINNER)
    assert s["landed_cost_usd"] == pytest.approx(landed, abs=0.005)
    assert s["payment_fee_usd"] == pytest.approx(fee, abs=0.005)
    assert s["return_buffer_usd"] == pytest.approx(ret, abs=0.005)
    assert s["gross_before_ads_usd"] == pytest.approx(gross, abs=0.005)
    assert s["net_profit_usd"] == pytest.approx(net, abs=0.005)
    assert s["net_margin_pct"] == pytest.approx(margin, abs=0.005)
    assert s["breakeven_roas"] == round(WINNER["sale_price_usd"] / gross, 2)
    assert s["verdict"] == "winner"
    assert s["inputs"]["ad_cpa_usd"] == 12.0 and s["inputs"]["shipping_days"] == 7


def test_score_borderline_thin_profit():
    d = {"unit_cost_usd": 15, "shipping_cost_usd": 5, "sale_price_usd": 45.0}
    s = score_product(d)
    _, _, _, _, net, margin = _expected(d)
    assert 15 <= margin < 25 and net > 0
    assert s["verdict"] == "borderline"
    assert any("Thin profit" in r or "between" in r for r in s["verdict_reasons"])


def test_score_borderline_slow_shipping_13_to_15():
    s = score_product({**WINNER, "shipping_days": 14})
    assert s["verdict"] == "borderline"
    assert any("14 days" in r for r in s["verdict_reasons"])


def test_score_reject_unprofitable():
    s = score_product({"unit_cost_usd": 20, "shipping_cost_usd": 6, "sale_price_usd": 29.99})
    assert s["net_profit_usd"] < 0
    assert s["verdict"] == "reject"
    assert any("Loses money" in r for r in s["verdict_reasons"])


def test_score_reject_low_margin_even_if_profitable():
    d = {"unit_cost_usd": 15, "shipping_cost_usd": 5, "sale_price_usd": 39.99}
    s = score_product(d)
    assert s["net_profit_usd"] > 0 and s["net_margin_pct"] < 15
    assert s["verdict"] == "reject"


def test_score_reject_slow_shipping():
    s = score_product({**WINNER, "shipping_days": 16})
    assert s["verdict"] == "reject"
    assert any("over 15 days" in r for r in s["verdict_reasons"])


def test_score_reject_zero_or_negative_gross_before_ads():
    s = score_product({"unit_cost_usd": 30, "shipping_cost_usd": 6, "sale_price_usd": 29.99})
    assert s["gross_before_ads_usd"] < 0
    assert s["breakeven_roas"] is None
    assert s["verdict"] == "reject"
    assert any("Nothing left before ads" in r for r in s["verdict_reasons"])
    # Exactly zero gross before ads.
    price = 20.0
    landed = price - (price * 0.029 + 0.30) - price * 0.05
    z = score_product({"unit_cost_usd": landed, "sale_price_usd": price})
    assert z["gross_before_ads_usd"] == pytest.approx(0.0, abs=0.005)
    assert z["breakeven_roas"] is None and z["verdict"] == "reject"


def test_score_is_deterministic_and_validates():
    assert score_product(WINNER) == score_product(WINNER)
    from arme_v2.modules.dropship import DropshipError
    for bad in ({}, {"sale_price_usd": -1}, {"sale_price_usd": 10, "unit_cost_usd": "abc"},
                {"sale_price_usd": 10, "shipping_days": 2.5}, {"sale_price_usd": float("nan")}):
        with pytest.raises(DropshipError):
            score_product(bad)


# ------------------------------------------------------------------------- auth
ROUTES = [
    ("get", "/api/dropship/products"),
    ("post", "/api/dropship/products"),
    ("post", "/api/dropship/products/1/generate-copy"),
    ("patch", "/api/dropship/products/1"),
    ("post", "/api/dropship/score"),
    ("get", "/api/dropship/products/1"),
]


@pytest.mark.parametrize("method,path", ROUTES)
def test_auth_required(client, method, path):
    r = getattr(client, method)(path, **({"json": {}} if method in ("post", "patch") else {}))
    assert r.status_code == 401
    r = getattr(client, method)(path, headers={"Authorization": "Bearer wrong-token"},
                                **({"json": {}} if method in ("post", "patch") else {}))
    assert r.status_code == 403


# ------------------------------------------------------------------ CRUD + API
def test_create_list_and_summary(client, auth_headers):
    r = client.post("/api/dropship/products", json={"title": "Magnetic Cable Organizer", "niche": "desk",
                                                    "supplier_platform": "CJdropshipping", **WINNER}, headers=auth_headers)
    assert r.status_code == 201, r.text
    p = r.json()["product"]
    assert p["slug"] == "magnetic-cable-organizer"
    assert p["status"] == "scouted" and p["verdict"] == "winner"
    assert p["payment_fee_pct"] == 2.9 and p["ad_cpa_usd"] == 12.0 and p["shipping_days"] == 7
    assert p["product_copy"] is None and p["copy_generation_mode"] is None
    assert isinstance(p["verdict_reasons"], list) and p["verdict_reasons"]

    r2 = client.post("/api/dropship/products", json={"title": "Magnetic Cable Organizer", "unit_cost_usd": 20,
                                                     "shipping_cost_usd": 6, "sale_price_usd": 29.99}, headers=auth_headers)
    assert r2.status_code == 201
    assert r2.json()["product"]["slug"] == "magnetic-cable-organizer-2"

    lst = client.get("/api/dropship/products", headers=auth_headers).json()
    assert [x["id"] for x in lst["products"]] == [r2.json()["product"]["id"], p["id"]]  # newest first
    assert lst["summary"] == {"total": 2, "winners": 1, "borderline": 0, "rejected": 1, "listed": 0}


def test_create_validation(client, auth_headers):
    assert client.post("/api/dropship/products", json={"title": "No price"}, headers=auth_headers).status_code == 422
    assert client.post("/api/dropship/products", json={"sale_price_usd": 10}, headers=auth_headers).status_code == 422
    assert client.post("/api/dropship/products", json={"title": "Neg", "sale_price_usd": 10, "unit_cost_usd": -2},
                       headers=auth_headers).status_code == 422
    assert client.post("/api/dropship/products", json={"title": "Bad url", "sale_price_usd": 10,
                                                       "supplier_url": "javascript:alert(1)"},
                       headers=auth_headers).status_code == 422


def test_patch_status_and_automatic_rescoring(client, auth_headers):
    pid = client.post("/api/dropship/products", json={"title": "Patch Me", **WINNER}, headers=auth_headers).json()["product"]["id"]
    r = client.patch(f"/api/dropship/products/{pid}", json={"status": "listed", "notes": "listed on Shopify"}, headers=auth_headers)
    assert r.status_code == 200
    p = r.json()["product"]
    assert p["status"] == "listed" and p["notes"] == "listed on Shopify" and p["verdict"] == "winner"

    r = client.patch(f"/api/dropship/products/{pid}", json={"unit_cost_usd": 30, "shipping_cost_usd": 6,
                                                           "sale_price_usd": 29.99}, headers=auth_headers)
    p = r.json()["product"]
    assert p["verdict"] == "reject" and p["breakeven_roas"] is None and p["status"] == "listed"

    r = client.patch(f"/api/dropship/products/{pid}", json={**WINNER, "shipping_days": 14}, headers=auth_headers)
    assert r.json()["product"]["verdict"] == "borderline"

    assert client.patch(f"/api/dropship/products/{pid}", json={"status": "bogus"}, headers=auth_headers).status_code == 422
    assert client.patch("/api/dropship/products/9999", json={"status": "paused"}, headers=auth_headers).status_code == 404

    summary = client.get("/api/dropship/products", headers=auth_headers).json()["summary"]
    assert summary["listed"] == 1 and summary["borderline"] == 1


def test_stateless_score_endpoint(client, auth_headers):
    r = client.post("/api/dropship/score", json=WINNER, headers=auth_headers)
    assert r.status_code == 200
    body = r.json()
    assert body["saved"] is False
    assert body["score"]["verdict"] == "winner"
    for k in ("landed_cost_usd", "payment_fee_usd", "return_buffer_usd", "gross_before_ads_usd",
              "net_profit_usd", "net_margin_pct", "breakeven_roas", "verdict_reasons", "formulas"):
        assert k in body["score"]
    assert client.get("/api/dropship/products", headers=auth_headers).json()["summary"]["total"] == 0
    assert client.post("/api/dropship/score", json={"sale_price_usd": 0}, headers=auth_headers).status_code == 422


def test_overview_includes_dropship_counts(client, auth_headers):
    client.post("/api/dropship/products", json={"title": "Winner", **WINNER}, headers=auth_headers)
    client.post("/api/dropship/products", json={"title": "Loser", "unit_cost_usd": 30, "sale_price_usd": 20}, headers=auth_headers)
    ov = client.get("/api/overview", headers=auth_headers).json()
    assert ov["dropship_products_count"] == 2
    assert ov["dropship_winners_count"] == 1
    assert ov["modules"]["dropship"]["products_total"] == 2
    assert ov["modules"]["dropship"]["winners"] == 1
    # Existing overview fields untouched.
    assert "offer_leads_count" in ov and "crew" in ov["modules"]


def test_migration_preserves_existing_tables(settings):
    # Simulate an older database without dropship_products.
    conn = sqlite3.connect(settings.db_path)
    conn.execute("CREATE TABLE offer_leads (id INTEGER PRIMARY KEY AUTOINCREMENT, offer_slug TEXT NOT NULL DEFAULT 'highlevel', "
                 "name TEXT NOT NULL, business_name TEXT NOT NULL DEFAULT '', trade TEXT NOT NULL DEFAULT '', email TEXT NOT NULL, "
                 "phone TEXT NOT NULL DEFAULT '', highlevel_signup_confirmed INTEGER NOT NULL DEFAULT 0, notes TEXT NOT NULL DEFAULT '', "
                 "status TEXT NOT NULL DEFAULT 'new', created_at TEXT NOT NULL)")
    conn.execute("INSERT INTO offer_leads (name, email, created_at) VALUES ('Old Lead', 'old@example.test', 'x')")
    conn.commit()
    conn.close()
    db = Database(settings.db_path)
    Database(settings.db_path)  # idempotent second init
    with db.session() as c:
        assert c.execute("SELECT COUNT(*) FROM offer_leads").fetchone()[0] == 1
        cols = {r[1] for r in c.execute("PRAGMA table_info(dropship_products)").fetchall()}
    for col in ("slug", "verdict_reasons_json", "copy_generation_mode", "breakeven_roas", "product_copy_json", "ad_hooks_json"):
        assert col in cols
    assert db.journal_mode().lower() == "wal"


# --------------------------------------------------------------- copy generation
def _assert_assets(product):
    c = product["product_copy"]
    assert set(c) >= {"headline", "subheadline", "bullets", "shipping_note", "faq"}
    assert len(c["bullets"]) == 5 and len(c["faq"]) == 3
    assert len(product["ad_hooks"]) == 3
    for h in product["ad_hooks"]:
        assert set(h) == {"hook", "angle", "cta"}
    blob = json.dumps(product["product_copy"]).lower() + json.dumps(product["ad_hooks"]).lower()
    for banned in ("testimonial", "best seller", "bestseller", "5-star", "review"):
        assert banned not in blob


def test_generate_copy_template_fallback(client, auth_headers):
    pid = client.post("/api/dropship/products", json={"title": "Pet Hair Remover", "niche": "pet supplies",
                                                      **WINNER, "shipping_days": 9}, headers=auth_headers).json()["product"]["id"]
    r = client.post(f"/api/dropship/products/{pid}/generate-copy", headers=auth_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["generation_mode"] == "template"
    assert body["product"]["copy_generation_mode"] == "template"
    _assert_assets(body["product"])
    assert body["product"]["product_copy"]["shipping_note"] == shipping_note(9)
    assert "9 days" in body["product"]["product_copy"]["shipping_note"]
    # Persisted
    got = client.get(f"/api/dropship/products/{pid}", headers=auth_headers).json()["product"]
    assert got["product_copy"] == body["product"]["product_copy"]
    assert client.post("/api/dropship/products/9999/generate-copy", headers=auth_headers).status_code == 404


def _gemini_response(text):
    return httpx.Response(200, json={
        "steps": [{"type": "model_output", "content": [{"type": "text", "text": text}]}],
        "usage": {"total_input_tokens": 600, "total_output_tokens": 700},
    })


def _llm_assets(headline="Keep Cables Tidy on Your Desk", extra_bullet=None):
    bullets = ["Keeps charging cables in one place", "Sits on a desk or nightstand", "Simple to set up",
               "Compact footprint", "Check the listing for size and colour options"]
    if extra_bullet:
        bullets[0] = extra_bullet
    return {
        "product_copy": {
            "headline": headline,
            "subheadline": "A simple way to organise charging cables.",
            "bullets": bullets,
            "shipping_note": "Ships in 1 day, guaranteed!",  # must be overridden by the honest estimate
            "faq": [
                {"question": "How long does shipping take?", "answer": "See the delivery estimate on this page."},
                {"question": "What is included?", "answer": "See the product description for what is included."},
                {"question": "Can I return it?", "answer": "Contact us and we will help under our return policy."},
            ],
        },
        "ad_hooks": [
            {"hook": "Tired of tangled cables?", "angle": "problem", "cta": "See how it works"},
            {"hook": "Desk reset in 10 seconds", "angle": "demo", "cta": "Tap for details"},
            {"hook": "Where do your cables go?", "angle": "question", "cta": "Link in bio"},
        ],
    }


def _mock(monkeypatch, responder):
    calls = []

    def handler(request):
        calls.append(request)
        return responder(request)

    monkeypatch.setattr(llm_module, "_default_transport", lambda: httpx.MockTransport(handler))
    return calls


def _ledger(cfg):
    db = Database(cfg.db_path)
    with db.session() as c:
        return [dict(r) for r in c.execute("SELECT * FROM spend_ledger ORDER BY id").fetchall()]


def test_generate_copy_mocked_llm(monkeypatch, settings, auth_headers):
    calls = _mock(monkeypatch, lambda req: _gemini_response("\x60\x60\x60json\n" + json.dumps(_llm_assets()) + "\n\x60\x60\x60"))
    cfg = replace(settings, llm_api_key=FAKE_KEY)
    with TestClient(create_app(cfg)) as tc:
        pid = tc.post("/api/dropship/products", json={"title": "Cable Organizer", **WINNER, "shipping_days": 10},
                      headers=auth_headers).json()["product"]["id"]
        body = tc.post(f"/api/dropship/products/{pid}/generate-copy", headers=auth_headers).json()
    assert body["generation_mode"] == "llm"
    assert len(calls) == 1
    p = body["product"]
    assert p["product_copy"]["headline"] == "Keep Cables Tidy on Your Desk"
    assert p["product_copy"]["shipping_note"] == shipping_note(10)
    _assert_assets(p)
    ledger = _ledger(cfg)
    assert any(row["module"] == "llm" and "dropship_copy" in row["description"] and row["amount_usd"] > 0 for row in ledger)
    assert FAKE_KEY not in json.dumps(body)


@pytest.mark.parametrize("responder", [
    lambda req: httpx.Response(500, text="boom"),
    lambda req: _gemini_response("not json at all"),
    lambda req: _gemini_response(json.dumps({"product_copy": {"headline": "x"}, "ad_hooks": []})),
    lambda req: _gemini_response(json.dumps(_llm_assets(extra_bullet="Rated 5 stars by 10,000 happy customers"))),
])
def test_generate_copy_llm_failure_or_dishonest_falls_back(monkeypatch, settings, auth_headers, responder):
    _mock(monkeypatch, responder)
    cfg = replace(settings, llm_api_key=FAKE_KEY)
    with TestClient(create_app(cfg)) as tc:
        pid = tc.post("/api/dropship/products", json={"title": "Cable Organizer", **WINNER},
                      headers=auth_headers).json()["product"]["id"]
        body = tc.post(f"/api/dropship/products/{pid}/generate-copy", headers=auth_headers).json()
    assert body["generation_mode"] == "llm_fallback_template"
    _assert_assets(body["product"])


def test_generate_copy_spend_cap_blocks_llm(monkeypatch, settings, auth_headers):
    calls = _mock(monkeypatch, lambda req: _gemini_response(json.dumps(_llm_assets())))
    cfg = replace(settings, llm_api_key=FAKE_KEY)
    app = create_app(cfg)
    app.state.gate.record_spend("test", "prefill", float(cfg.daily_spend_cap_usd))
    with TestClient(app) as tc:
        pid = tc.post("/api/dropship/products", json={"title": "Cable Organizer", **WINNER},
                      headers=auth_headers).json()["product"]["id"]
        body = tc.post(f"/api/dropship/products/{pid}/generate-copy", headers=auth_headers).json()
    assert calls == []
    assert body["generation_mode"] == "llm_fallback_template"


def test_console_has_dropship_section(client):
    html = client.get("/console").text
    assert "Dropship Scout" in html and "/api/dropship/products" in html and "Generate Copy &amp; Hooks" in html

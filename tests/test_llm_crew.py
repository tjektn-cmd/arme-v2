"""Mocked tests for the provider-agnostic LLM adapter and Crew Strategist wiring."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from arme_v2.config import DEFAULT_LLM_MODELS, Settings, load_settings
from arme_v2.db import Database
from arme_v2.main import create_app
from arme_v2.modules.crew import FTC_DISCLOSURE_TEXT
from arme_v2.modules.llm import LLMClient, strip_markdown_fences

FAKE_LLM_KEY = "test-llm-key-NEVER-LEAK-9f3a"
AUTH_TOKEN = "test-secret-token-12345"
HVAC_SLUGS = ["jobber", "housecall-pro", "freshbooks", "quickbooks"]


def _settings(tmp_path: Path, **overrides) -> Settings:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    values = dict(
        data_dir=data_dir,
        db_path=data_dir / "arme_v2_test.db",
        api_token=AUTH_TOKEN,
        token_auto_generated=False,
        daily_spend_cap_usd=100.0,
        disk_max_percent=95.0,
        watchdog_interval_seconds=3600,
        llm_api_key="",
        llm_provider="gemini",
        llm_model="",
        llm_timeout_seconds=45,
    )
    values.update(overrides)
    settings = Settings(**values)
    settings.ensure_dirs()
    return settings


def _client(settings: Settings) -> TestClient:
    return TestClient(create_app(settings))


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {AUTH_TOKEN}"}


def _configure(client: TestClient, slugs: list[str]) -> None:
    for slug in slugs:
        res = client.patch(
            f"/api/affiliate/links/{slug}",
            json={"destination_url": f"https://partner.example.test/{slug}?ref=thomas"},
            headers=_headers(),
        )
        assert res.status_code == 200, res.text


def _safe_guide_html(slugs: list[str], extra: str = "") -> str:
    rows = []
    for slug in slugs:
        rows.append(
            "<tr>"
            f"<td><strong>{slug}</strong></td>"
            "<td>HVAC companies</td>"
            "<td>Scheduling and invoicing for field teams</td>"
            "<td>Monthly subscription; confirm current pricing</td>"
            f'<td><a class="btn" href="/go/{slug}" rel="sponsored nofollow noopener">Visit {slug}</a></td>'
            "</tr>"
        )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>HVAC software comparison</title>
</head>
<body>
  <div class="disclosure" data-affiliate-disclosure="true">{FTC_DISCLOSURE_TEXT}</div>
  <main>
    <h1>Best Small-Business Software for HVAC companies</h1>
    <p class="lead">A practical comparison of field-service tools. Confirm details on each vendor site.</p>
    <h2>Comparison</h2>
    <table>
      <thead><tr><th>Software</th><th>Good fit for</th><th>Pros</th><th>Cons</th><th>Link</th></tr></thead>
      <tbody>
        {"".join(rows)}
      </tbody>
    </table>
    {extra}
    <footer>Independent comparison. Not endorsed by the listed vendors.</footer>
  </main>
</body>
</html>
"""


class FakeResponse:
    def __init__(self, data, status_code: int = 200, text: str | None = None):
        self._data = data
        self.status_code = status_code
        self.text = text if text is not None else json.dumps(data)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=httpx.Request("POST", "https://example.test"),
                response=httpx.Response(self.status_code),
            )

    def json(self):
        return self._data


def _spend_rows(settings: Settings) -> list[dict]:
    db = Database(settings.db_path)
    with db.session() as conn:
        rows = conn.execute("SELECT * FROM spend_ledger ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]


def _assert_no_key(blob: str) -> None:
    assert FAKE_LLM_KEY not in blob
    assert "ARME_LLM_API_KEY" not in blob or FAKE_LLM_KEY not in blob


# ---------------------------------------------------------------- config
def test_load_settings_llm_defaults_and_public_summary(tmp_path, monkeypatch):
    monkeypatch.setenv("ARME_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARME_DB_PATH", str(tmp_path / "data" / "arme.db"))
    monkeypatch.delenv("ARME_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("ARME_LLM_API_KEY", raising=False)
    monkeypatch.delenv("ARME_LLM_MODEL", raising=False)
    monkeypatch.delenv("ARME_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("ARME_LLM_TIMEOUT_SECONDS", raising=False)

    settings = load_settings()
    assert settings.llm_provider == "gemini"
    assert settings.llm_api_key == ""
    assert settings.resolved_llm_model == "gemini-3.5-flash-lite"
    assert settings.llm_timeout_seconds == 45
    public = settings.public_summary()
    assert public["llm_configured"] is False
    assert public["llm_provider"] == "gemini"
    assert public["llm_model"] == "gemini-3.5-flash-lite"
    assert "llm_api_key" not in public
    assert settings.to_public_dict() == public

    monkeypatch.setenv("ARME_LLM_PROVIDER", "openai")
    openai_settings = load_settings()
    assert openai_settings.resolved_llm_model == DEFAULT_LLM_MODELS["openai"]

    monkeypatch.setenv("ARME_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ARME_LLM_API_KEY", FAKE_LLM_KEY)
    keyed = load_settings()
    assert keyed.llm_configured is True
    assert keyed.resolved_llm_model == DEFAULT_LLM_MODELS["anthropic"]
    dumped = json.dumps(keyed.to_public_dict())
    assert FAKE_LLM_KEY not in dumped
    assert "llm_api_key" not in keyed.to_public_dict()


def test_strip_markdown_fences():
    html = "<html><body>ok</body></html>"
    assert strip_markdown_fences(f"```html\n{html}\n```") == html
    assert strip_markdown_fences(html) == html


# ---------------------------------------------------------------- template mode
def test_no_key_uses_template_mode(client, auth_headers):
    overview = client.get("/api/overview", headers=auth_headers).json()
    assert overview["config"]["llm_configured"] is False
    assert overview["config"]["llm_provider"] == "gemini"
    assert overview["config"]["llm_model"] == "gemini-3.5-flash-lite"
    assert overview["modules"]["crew"]["strategist_mode"] == "template"
    assert "llm_provider" not in overview["modules"]["crew"]

    generated = client.post("/api/crew/strategist/generate", json={"trade": "hvac"}, headers=auth_headers).json()
    assert generated["rationale"]["generator"] == "template"
    assert generated["rationale"]["generation"] == "template"
    assert "Affiliate disclosure" in generated["guide"]["html_content"]

    cortex = client.get("/api/crew/cortex", params={"role": "strategist"}, headers=auth_headers).json()["entries"]
    entry = json.loads(cortex[0]["entry"])
    assert entry["generation"] == "template"

    console = client.get("/console")
    assert "LLM: template mode (no key set)" in console.text


# ---------------------------------------------------------------- provider success
@pytest.mark.parametrize(
    "provider,model,url_part,response_builder,header_check",
    [
        (
            "gemini",
            "gemini-3.5-flash-lite",
            "/v1beta/interactions",
            lambda html: {
                "steps": [{"type": "model_output", "content": [{"type": "text", "text": html}]}],
                "usage": {"total_input_tokens": 120, "total_output_tokens": 340},
            },
            lambda headers: headers.get("x-goog-api-key") == FAKE_LLM_KEY,
        ),
        (
            "openai",
            "gpt-4o-mini",
            "/chat/completions",
            lambda html: {
                "choices": [{"message": {"content": html}}],
                "usage": {"prompt_tokens": 80, "completion_tokens": 210},
            },
            lambda headers: headers.get("Authorization") == f"Bearer {FAKE_LLM_KEY}",
        ),
        (
            "anthropic",
            "claude-3-5-haiku-latest",
            "/v1/messages",
            lambda html: {
                "content": [{"type": "text", "text": html}],
                "usage": {"input_tokens": 90, "output_tokens": 220},
            },
            lambda headers: headers.get("x-api-key") == FAKE_LLM_KEY
            and headers.get("anthropic-version") == "2023-06-01",
        ),
    ],
)
def test_mocked_provider_generates_guide_logs_spend_and_passes_red_team(
    tmp_path, monkeypatch, provider, model, url_part, response_builder, header_check
):
    settings = _settings(tmp_path, llm_api_key=FAKE_LLM_KEY, llm_provider=provider, llm_model=model)
    html = _safe_guide_html(HVAC_SLUGS)
    fenced = f"```html\n{html}\n```"
    calls: list[dict] = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append({"url": url, "headers": headers or {}, "json": json or {}, "timeout": timeout})
        return FakeResponse(response_builder(fenced))

    monkeypatch.setattr(httpx, "post", fake_post)

    with _client(settings) as client:
        _configure(client, HVAC_SLUGS)
        overview = client.get("/api/overview", headers=_headers()).json()
        assert overview["config"]["llm_configured"] is True
        assert overview["config"]["llm_provider"] == provider
        assert overview["config"]["llm_model"] == model
        assert overview["modules"]["crew"]["strategist_mode"] == "llm"
        assert overview["modules"]["crew"]["llm_provider"] == provider
        assert overview["modules"]["crew"]["llm_model"] == model

        generated = client.post(
            "/api/crew/strategist/generate", json={"trade": "hvac"}, headers=_headers()
        ).json()
        assert generated["rationale"]["generator"] == "llm"
        assert generated["rationale"]["generation"] == "llm"
        body = generated["guide"]["html_content"]
        assert "```" not in body
        assert 'data-affiliate-disclosure="true"' in body
        assert 'href="/go/jobber"' in body
        assert "<th>Pros</th>" in body and "<th>Cons</th>" in body

        slug = generated["guide"]["slug"]
        audit = client.post(f"/api/crew/red-team/{slug}", headers=_headers()).json()
        assert audit["passed"] is True

        cortex = client.get("/api/crew/cortex", params={"role": "strategist"}, headers=_headers()).json()["entries"]
        entry = json.loads(cortex[0]["entry"])
        assert entry["generation"] == "llm"
        assert entry["generator"] == "llm"

    assert len(calls) == 1
    assert url_part in calls[0]["url"]
    assert header_check(calls[0]["headers"])
    assert calls[0]["timeout"] == 45
    if provider == "gemini":
        assert calls[0]["json"]["model"] == model
        assert "input" in calls[0]["json"]
        assert "/go/jobber" in calls[0]["json"]["input"]
        assert "Affiliate disclosure" in calls[0]["json"]["input"]
    elif provider == "anthropic":
        assert calls[0]["json"]["model"] == model
        assert "system" in calls[0]["json"]
    else:
        assert calls[0]["json"]["model"] == model
        assert calls[0]["json"]["messages"][0]["role"] == "system"

    spends = _spend_rows(settings)
    llm_spends = [row for row in spends if row["module"] == "llm"]
    assert len(llm_spends) == 1
    assert llm_spends[0]["amount_usd"] >= 0.0001


def test_gemini_openai_compat_base_url(tmp_path, monkeypatch):
    settings = _settings(
        tmp_path,
        llm_api_key=FAKE_LLM_KEY,
        llm_provider="gemini",
        llm_base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
    )
    html = _safe_guide_html(HVAC_SLUGS)
    calls: list[str] = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        assert headers["Authorization"] == f"Bearer {FAKE_LLM_KEY}"
        assert "messages" in json
        return FakeResponse(
            {"choices": [{"message": {"content": html}}], "usage": {"prompt_tokens": 10, "completion_tokens": 20}}
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    with _client(settings) as client:
        generated = client.post(
            "/api/crew/strategist/generate", json={"trade": "hvac"}, headers=_headers()
        ).json()
        assert generated["rationale"]["generator"] == "llm"
    assert calls and calls[0].endswith("/chat/completions")
    assert "/openai/" in calls[0]


# ---------------------------------------------------------------- red team on LLM output
@pytest.mark.parametrize(
    "extra,failed_check",
    [
        ("<p>Guaranteed income if you sign up today!</p>", "no_hype_or_income_claims"),
        ("<script>alert(1)</script>", "html_safety"),
    ],
)
def test_red_team_blocks_unsafe_llm_output(tmp_path, monkeypatch, extra, failed_check):
    settings = _settings(tmp_path, llm_api_key=FAKE_LLM_KEY)
    html = _safe_guide_html(HVAC_SLUGS, extra=extra)

    def fake_post(url, headers=None, json=None, timeout=None):
        return FakeResponse(
            {
                "steps": [{"type": "model_output", "content": [{"type": "text", "text": html}]}],
                "usage": {"total_input_tokens": 10, "total_output_tokens": 20},
            }
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    with _client(settings) as client:
        _configure(client, HVAC_SLUGS)
        generated = client.post(
            "/api/crew/strategist/generate", json={"trade": "hvac"}, headers=_headers()
        ).json()
        assert generated["rationale"]["generator"] == "llm"
        audit = client.post(
            f"/api/crew/red-team/{generated['guide']['slug']}", headers=_headers()
        ).json()
        assert audit["passed"] is False
        assert audit["checks"][failed_check]["passed"] is False
        blocked = client.post(
            f"/api/crew/guides/{generated['guide']['slug']}/submit", headers=_headers()
        )
        assert blocked.status_code == 409


def test_red_team_blocks_llm_output_without_disclosure(tmp_path, monkeypatch):
    settings = _settings(tmp_path, llm_api_key=FAKE_LLM_KEY)
    html = _safe_guide_html(HVAC_SLUGS).replace("data-affiliate-disclosure", "data-removed").replace(
        "Affiliate disclosure", "Note"
    ).replace("affiliate links", "links").replace("may earn a commission", "may benefit")

    def fake_post(url, headers=None, json=None, timeout=None):
        return FakeResponse(
            {
                "steps": [{"type": "model_output", "content": [{"type": "text", "text": html}]}],
                "usage": {"total_input_tokens": 10, "total_output_tokens": 20},
            }
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    with _client(settings) as client:
        _configure(client, HVAC_SLUGS)
        generated = client.post(
            "/api/crew/strategist/generate", json={"trade": "hvac"}, headers=_headers()
        ).json()
        audit = client.post(
            f"/api/crew/red-team/{generated['guide']['slug']}", headers=_headers()
        ).json()
        assert audit["passed"] is False
        assert audit["checks"]["ftc_disclosure"]["passed"] is False


# ---------------------------------------------------------------- fallbacks
def test_spend_cap_falls_back_with_zero_http_calls(tmp_path, monkeypatch):
    settings = _settings(tmp_path, llm_api_key=FAKE_LLM_KEY, daily_spend_cap_usd=0.01)
    calls = {"n": 0}

    def fake_post(*args, **kwargs):
        calls["n"] += 1
        raise AssertionError("HTTP must not be called after the daily spend cap is reached")

    monkeypatch.setattr(httpx, "post", fake_post)

    with _client(settings) as client:
        client.app.state.gate.record_spend("test", "prefill cap", 0.01)
        generated = client.post(
            "/api/crew/strategist/generate", json={"trade": "hvac"}, headers=_headers()
        ).json()
        assert generated["rationale"]["generator"] == "template"
        assert generated["rationale"]["generation"] == "llm_fallback_template"
        assert "Affiliate disclosure" in generated["guide"]["html_content"]
        cortex = client.get("/api/crew/cortex", params={"role": "strategist"}, headers=_headers()).json()["entries"]
        assert json.loads(cortex[0]["entry"])["generation"] == "llm_fallback_template"

    assert calls["n"] == 0
    llm_spends = [row for row in _spend_rows(settings) if row["module"] == "llm"]
    assert llm_spends == []


def test_provider_error_and_timeout_fall_back_to_template(tmp_path, monkeypatch, caplog):
    settings = _settings(tmp_path, llm_api_key=FAKE_LLM_KEY)

    def error_post(url, headers=None, json=None, timeout=None):
        return FakeResponse({"error": f"bad key {FAKE_LLM_KEY}"}, status_code=500, text=f"upstream {FAKE_LLM_KEY}")

    monkeypatch.setattr(httpx, "post", error_post)
    with caplog.at_level(logging.WARNING):
        with _client(settings) as client:
            generated = client.post(
                "/api/crew/strategist/generate", json={"trade": "hvac"}, headers=_headers()
            ).json()
            assert generated["rationale"]["generation"] == "llm_fallback_template"
            assert generated["rationale"]["generator"] == "template"
            assert "Affiliate disclosure" in generated["guide"]["html_content"]
    assert FAKE_LLM_KEY not in caplog.text

    def timeout_post(url, headers=None, json=None, timeout=None):
        raise httpx.TimeoutException(f"timed out contacting provider with {FAKE_LLM_KEY}")

    monkeypatch.setattr(httpx, "post", timeout_post)
    timeout_dir = tmp_path / "timeout"
    timeout_dir.mkdir()
    timeout_settings = _settings(timeout_dir, llm_api_key=FAKE_LLM_KEY)
    with caplog.at_level(logging.WARNING):
        with _client(timeout_settings) as client:
            generated = client.post(
                "/api/crew/strategist/generate", json={"trade": "plumbing"}, headers=_headers()
            ).json()
            assert generated["rationale"]["generation"] == "llm_fallback_template"
            cortex = client.get("/api/crew/cortex", headers=_headers()).text
            assert FAKE_LLM_KEY not in cortex
    assert FAKE_LLM_KEY not in caplog.text


# ---------------------------------------------------------------- secret hygiene
def test_api_key_never_leaks_to_overview_cortex_console_or_logs(tmp_path, monkeypatch, caplog):
    settings = _settings(tmp_path, llm_api_key=FAKE_LLM_KEY, llm_provider="openai")
    html = _safe_guide_html(HVAC_SLUGS)

    def fake_post(url, headers=None, json=None, timeout=None):
        return FakeResponse(
            {
                "choices": [{"message": {"content": html}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 34},
            }
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    with caplog.at_level(logging.DEBUG):
        with _client(settings) as client:
            overview = client.get("/api/overview", headers=_headers())
            _assert_no_key(overview.text)
            assert "llm_api_key" not in overview.json()["config"]
            assert overview.json()["config"]["llm_configured"] is True

            generated = client.post(
                "/api/crew/strategist/generate", json={"trade": "hvac"}, headers=_headers()
            )
            _assert_no_key(generated.text)

            cortex = client.get("/api/crew/cortex", headers=_headers())
            _assert_no_key(cortex.text)

            console = client.get("/console")
            _assert_no_key(console.text)
            home = client.get("/")
            _assert_no_key(home.text)

            public = settings.to_public_dict()
            assert FAKE_LLM_KEY not in json.dumps(public)
            assert "llm_api_key" not in public

    log_blob = caplog.text + "".join(str(getattr(r, "extra_fields", "")) for r in caplog.records)
    assert FAKE_LLM_KEY not in log_blob

    # Direct client error path also redacts the key.
    client_llm = LLMClient(settings, governance=_DummyGate())
    redacted = client_llm._redact(f"provider rejected {FAKE_LLM_KEY}")
    assert FAKE_LLM_KEY not in redacted
    assert "[REDACTED]" in redacted


class _DummyGate:
    def daily_spend_usd(self) -> float:
        return 0.0

    def record_spend(self, *args, **kwargs) -> None:
        return None

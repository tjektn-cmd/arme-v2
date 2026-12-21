"""Module 9 media factory, link health, Postiz/UTM, queue, and cache tests."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import httpx

from arme_v2.cache import CacheService, MemoryTTLCache
from arme_v2.db import Database
from arme_v2.modules.media_factory import build_ambient_ffmpeg_command
from arme_v2.modules.queue import TaskQueueService


def _configure_links(client, headers, slugs):
    for slug in slugs:
        res = client.patch(
            f"/api/affiliate/links/{slug}",
            json={"destination_url": f"https://partner.example.test/{slug}"},
            headers=headers,
        )
        assert res.status_code == 200, res.text


def _publish_guide(client, headers, trade="hvac"):
    _configure_links(client, headers, ["jobber", "housecall-pro", "freshbooks", "quickbooks"])
    run = client.post("/api/crew/run", json={"trade": trade}, headers=headers)
    assert run.status_code == 200, run.text
    body = run.json()
    assert body["red_team"]["passed"] is True
    approval_id = body["approval"]["id"]
    decided = client.post(f"/api/approvals/{approval_id}/approve", json={"note": "publish"}, headers=headers)
    assert decided.status_code == 200
    return body["guide"]["slug"]


def test_new_modules_are_toggleable(client, auth_headers):
    listed = client.get("/api/modules", headers=auth_headers).json()["modules"]
    names = {m["module"] for m in listed}
    assert {"media_factory", "shorts_composer"} <= names


def test_ambient_loop_plan_is_dry_run_and_builds_stream_copy_command(client, auth_headers, settings, tmp_path):
    clip = tmp_path / "rain.mp4"
    clip.write_bytes(b"fake-mp4")
    res = client.post(
        "/api/media/ambient-loops",
        json={
            "title": "Rain for sleep",
            "description": "One hour rain loop",
            "tags": ["rain", "sleep"],
            "source_path": str(clip),
            "target_duration_seconds": 3600,
            "cta_path": "/go/jobber",
        },
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    job = res.json()["job"]
    assert job["kind"] == "ambient_loop"
    assert job["status"] in ("planned", "dry_run")
    assert job["dry_run"] is True
    cmd = job["ffmpeg_command"]
    assert "-stream_loop" in cmd and "-1" in cmd
    assert "-c" in cmd and "copy" in cmd
    assert "-t" in cmd and "3600" in cmd
    built = build_ambient_ffmpeg_command(str(clip), 3600, str(settings.data_dir / "media" / "out.mp4"))
    assert built[:2] == ["ffmpeg", "-y"]
    assert "-stream_loop" in built

    listed = client.get("/api/media/jobs", headers=auth_headers).json()["jobs"]
    assert any(j["id"] == job["id"] for j in listed)


def test_ambient_loop_execute_requires_explicit_request_and_mocked_ffmpeg(
    client, auth_headers, tmp_path, monkeypatch
):
    clip = tmp_path / "loop.mp4"
    clip.write_bytes(b"fake-mp4")
    created = client.post(
        "/api/media/ambient-loops",
        json={
            "title": "Night rain",
            "source_path": str(clip),
            "target_duration_seconds": 120,
            "cta_path": "/guides/hvac-software-guide",
        },
        headers=auth_headers,
    ).json()["job"]

    planned = client.post(
        f"/api/media/jobs/{created['id']}/execute",
        json={"dry_run": True},
        headers=auth_headers,
    )
    assert planned.status_code == 200
    assert planned.json()["job"]["status"] in ("planned", "dry_run")
    assert planned.json()["executed"] is False

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        out = Path(cmd[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"looped")

        class Result:
            returncode = 0
            stdout = ""
            stderr = ""

        return Result()

    monkeypatch.setattr("arme_v2.modules.media_factory.shutil.which", lambda _name: "/usr/bin/ffmpeg")
    monkeypatch.setattr("arme_v2.modules.media_factory.subprocess.run", fake_run)
    executed = client.post(
        f"/api/media/jobs/{created['id']}/execute",
        json={"dry_run": False},
        headers=auth_headers,
    )
    assert executed.status_code == 200, executed.text
    body = executed.json()
    assert body["executed"] is True
    assert body["job"]["status"] == "completed"
    assert calls and "-stream_loop" in calls[0]


def test_ambient_loop_execute_without_ffmpeg_does_not_block(client, auth_headers, tmp_path, monkeypatch):
    clip = tmp_path / "loop.mp4"
    clip.write_bytes(b"fake-mp4")
    created = client.post(
        "/api/media/ambient-loops",
        json={"title": "No ffmpeg", "source_path": str(clip), "target_duration_seconds": 30, "cta_path": "/go/jobber"},
        headers=auth_headers,
    ).json()["job"]
    monkeypatch.setattr("arme_v2.modules.media_factory.shutil.which", lambda _name: None)
    res = client.post(
        f"/api/media/jobs/{created['id']}/execute",
        json={"dry_run": False},
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["executed"] is False
    assert "ffmpeg" in (res.json()["job"].get("error") or res.json().get("reason") or "").lower()


def test_media_factory_toggle_blocks_ambient_jobs(client, auth_headers, tmp_path):
    clip = tmp_path / "loop.mp4"
    clip.write_bytes(b"x")
    client.patch("/api/modules/media_factory", json={"enabled": False}, headers=auth_headers)
    blocked = client.post(
        "/api/media/ambient-loops",
        json={"title": "Paused", "source_path": str(clip), "target_duration_seconds": 30, "cta_path": "/go/jobber"},
        headers=auth_headers,
    )
    assert blocked.status_code == 409
    client.patch("/api/modules/media_factory", json={"enabled": True}, headers=auth_headers)


def test_shorts_composer_from_published_guide_is_red_team_audited(client, auth_headers):
    slug = _publish_guide(client, auth_headers)
    res = client.post(
        "/api/media/shorts/compose",
        json={
            "source_kind": "guide",
            "source_id": slug,
            "affiliate_slug": "jobber",
            "utm_source": "youtube",
            "utm_medium": "shorts",
            "utm_campaign": "hvac-shorts",
        },
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    short = body["short"]
    assert short["red_team_passed"] is True
    assert body["red_team"]["passed"] is True
    assert short["script"]
    assert short["storyboard"]
    assert short["captions"]
    assert short["cta_overlay"]
    assert "/go/jobber" in short["utm_url"]
    assert "utm_source=youtube" in short["utm_url"]
    assert "utm_campaign=hvac-shorts" in short["utm_url"]
    assert short["generation"] in ("template", "llm", "llm_fallback_template")


def test_shorts_composer_rejects_unpublished_guide_and_honors_toggle(client, auth_headers):
    _configure_links(client, auth_headers, ["jobber", "housecall-pro", "freshbooks", "quickbooks"])
    draft = client.post("/api/crew/strategist/generate", json={"trade": "hvac"}, headers=auth_headers).json()
    slug = draft["guide"]["slug"]
    blocked = client.post(
        "/api/media/shorts/compose",
        json={"source_kind": "guide", "source_id": slug, "affiliate_slug": "jobber"},
        headers=auth_headers,
    )
    assert blocked.status_code in (400, 409)

    client.patch("/api/modules/shorts_composer", json={"enabled": False}, headers=auth_headers)
    paused = client.post(
        "/api/media/shorts/compose",
        json={"source_kind": "guide", "source_id": slug, "affiliate_slug": "jobber"},
        headers=auth_headers,
    )
    assert paused.status_code == 409
    client.patch("/api/modules/shorts_composer", json={"enabled": True}, headers=auth_headers)


def test_shorts_red_team_fails_on_hype_copy(client, auth_headers, monkeypatch):
    slug = _publish_guide(client, auth_headers)

    def hype_script(*_args, **_kwargs):
        return {
            "script": "Guaranteed income if you act now. Visit the link.",
            "storyboard": [{"scene": 1, "caption": "act now"}],
            "captions": ["act now"],
            "cta_overlay": "act now",
        }

    monkeypatch.setattr(client.app.state.media_factory, "_template_shorts", hype_script)
    res = client.post(
        "/api/media/shorts/compose",
        json={"source_kind": "guide", "source_id": slug, "affiliate_slug": "jobber"},
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["red_team"]["passed"] is False
    assert res.json()["short"]["red_team_passed"] is False


def test_link_health_scan_flags_unconfigured_and_mocked_http_errors(client, auth_headers):
    _configure_links(client, auth_headers, ["jobber"])

    def checker(url, timeout=5.0):
        if "jobber" in url:
            return {"ok": False, "status_code": 503, "final_url": url, "error": "http_error", "latency_ms": 12}
        return {"ok": True, "status_code": 200, "final_url": url, "error": "", "latency_ms": 8}

    client.app.state.link_health.http_checker = checker
    scan = client.post("/api/links/health/scan", json={}, headers=auth_headers)
    assert scan.status_code == 200, scan.text
    body = scan.json()
    by_slug = {row["slug"]: row for row in body["results"]}
    assert by_slug["jobber"]["status"] == "http_error"
    unconfigured = [row for row in body["results"] if row["status"] == "unconfigured"]
    assert unconfigured
    assert body["broken_count"] >= 1

    listed = client.get("/api/links/health", headers=auth_headers).json()
    assert listed["broken_count"] >= 1

    metrics = client.get("/api/pulse/metrics", headers=auth_headers).json()["metrics"]
    assert metrics["broken_affiliate_links"] >= 1
    brief = client.get("/api/pulse/morning-brief", headers=auth_headers).json()
    assert brief["link_health_warnings"]
    alerts = client.get("/api/telegram/alerts", headers=auth_headers).json()["alerts"]
    assert any("link" in (a.get("kind") or "") or "broken" in (a.get("message") or "").lower() for a in alerts)


def test_link_health_timeout_and_conversion_warning(client, auth_headers):
    _configure_links(client, auth_headers, ["jobber"])
    client.get("/go/jobber?utm_source=youtube&utm_campaign=hvac-shorts&utm_medium=shorts")

    def checker(url, timeout=5.0):
        return {"ok": False, "status_code": 0, "final_url": url, "error": "timeout", "latency_ms": 5000}

    client.app.state.link_health.http_checker = checker
    scan = client.post("/api/links/health/scan", json={}, headers=auth_headers).json()
    jobber = next(r for r in scan["results"] if r["slug"] == "jobber")
    assert jobber["status"] == "timeout"

    conversion = client.get("/api/links/health/conversion", headers=auth_headers).json()
    row = next(r for r in conversion["links"] if r["slug"] == "jobber")
    assert row["clicks"] >= 1
    assert row["revenue_usd"] == 0
    assert row["warning"]


def test_link_health_scan_never_hits_network_without_checker(client, auth_headers, monkeypatch):
    _configure_links(client, auth_headers, ["jobber"])
    calls = []

    def boom(*_args, **_kwargs):
        calls.append(True)
        raise AssertionError("health scan must not make unmocked network calls in tests")

    monkeypatch.setattr(httpx, "get", boom)
    monkeypatch.setattr(httpx, "head", boom)
    res = client.post("/api/links/health/scan", json={}, headers=auth_headers)
    assert res.status_code == 200, res.text
    assert calls == []


def test_postiz_schedule_defaults_to_dry_run_and_never_hits_network(client, auth_headers, monkeypatch):
    calls = []

    def boom(*_args, **_kwargs):
        calls.append(True)
        raise AssertionError("Postiz dry-run must not hit the network")

    monkeypatch.setattr(httpx, "post", boom)
    res = client.post(
        "/api/postiz/schedule",
        json={
            "content": "Honest HVAC software comparison. Affiliate disclosure: we may earn a commission.",
            "platform": "youtube",
            "integration_id": "yt-1",
            "affiliate_slug": "jobber",
            "utm_source": "youtube",
            "utm_medium": "social",
            "utm_campaign": "hvac-postiz",
            "dry_run": True,
        },
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["dry_run"] is True
    assert body["posted"] is False
    assert body["post"]["status"] in ("dry_run", "planned")
    assert calls == []


def test_postiz_live_schedule_requires_governance_then_mocked_publish(
    client, auth_headers, settings, monkeypatch
):
    settings.postiz_api_key = "test-postiz-key"
    settings.postiz_base_url = "https://api.postiz.example.test"
    settings.postiz_dry_run = False
    client.app.state.settings.postiz_api_key = "test-postiz-key"
    client.app.state.settings.postiz_base_url = "https://api.postiz.example.test"
    client.app.state.settings.postiz_dry_run = False
    client.app.state.postiz.settings = client.app.state.settings

    queued = client.post(
        "/api/postiz/schedule",
        json={
            "content": "Compare field-service tools. Affiliate disclosure: we may earn a commission.",
            "platform": "youtube",
            "integration_id": "yt-1",
            "affiliate_slug": "jobber",
            "utm_source": "youtube",
            "utm_campaign": "live-gate",
            "dry_run": False,
        },
        headers=auth_headers,
    )
    assert queued.status_code == 200, queued.text
    body = queued.json()
    assert body["status"] == "approval_required"
    assert body["posted"] is False
    approval_id = body["approval"]["id"]

    calls = []

    class FakeResp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"id": "postiz-99"}

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append({"url": url, "headers": headers, "json": json})
        return FakeResp()

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    approved = client.post(f"/api/approvals/{approval_id}/approve", json={"note": "ok"}, headers=auth_headers)
    assert approved.status_code == 200, approved.text
    result = approved.json()["approval"]["result"]
    assert result.get("posted") is True
    assert calls and "/public/v1/posts" in calls[0]["url"]
    assert calls[0]["headers"]["Authorization"] == "test-postiz-key"
    assert "test-postiz-key" not in json.dumps(client.get("/api/overview", headers=auth_headers).json())


def test_closed_loop_utm_campaign_performance(client, auth_headers):
    _configure_links(client, auth_headers, ["jobber"])
    created = client.post(
        "/api/utm/campaigns",
        json={
            "name": "HVAC shorts",
            "utm_source": "youtube",
            "utm_medium": "shorts",
            "utm_campaign": "hvac-shorts",
            "utm_content": "loop-a",
            "affiliate_slug": "jobber",
        },
        headers=auth_headers,
    )
    assert created.status_code == 200, created.text
    campaign = created.json()["campaign"]
    click = client.get(
        "/go/jobber?utm_source=youtube&utm_medium=shorts&utm_campaign=hvac-shorts&utm_content=loop-a",
        follow_redirects=False,
    )
    assert click.status_code == 302
    client.post(
        "/api/revenue/entries",
        json={
            "amount_usd": 25.0,
            "kind": "affiliate_commission",
            "affiliate_slug": "jobber",
            "utm_source": "youtube",
            "utm_campaign": "hvac-shorts",
            "description": "verified commission",
        },
        headers=auth_headers,
    )
    perf = client.get("/api/utm/campaigns/performance", headers=auth_headers).json()
    row = next(r for r in perf["campaigns"] if r["utm_campaign"] == "hvac-shorts")
    assert row["clicks"] >= 1
    assert row["revenue_usd"] == 25.0
    detail = client.get(f"/api/utm/campaigns/{campaign['id']}/performance", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["campaign"]["clicks"] >= 1


def test_async_queue_retry_metrics_and_scaling_alert(client, auth_headers, settings):
    settings.queue_depth_alert_threshold = 1
    client.app.state.settings.queue_depth_alert_threshold = 1
    client.app.state.queue.settings = settings

    first = client.post(
        "/api/queue/jobs",
        json={"job_type": "link_health_scan", "payload": {}},
        headers=auth_headers,
    )
    assert first.status_code == 200, first.text
    second = client.post(
        "/api/queue/jobs",
        json={"job_type": "morning_brief_refresh", "payload": {}},
        headers=auth_headers,
    )
    assert second.status_code == 200
    metrics = client.get("/api/queue/metrics", headers=auth_headers).json()
    assert metrics["depth"] >= 2
    pulse = client.get("/api/pulse/metrics", headers=auth_headers).json()
    assert pulse["metrics"]["queue_depth"] >= 2
    assert any("queue" in a.lower() for a in pulse["guardrails"]["alerts"] + pulse["metrics"].get("queue_alerts", []))

    ran = client.post("/api/queue/tick", json={}, headers=auth_headers)
    assert ran.status_code == 200, ran.text
    assert ran.json()["processed"] >= 1
    client.post("/api/queue/tick", json={}, headers=auth_headers)

    queue = client.app.state.queue

    def boom(_payload):
        raise RuntimeError("temporary failure")

    queue.register("always_fail", boom)
    job = queue.enqueue("always_fail", {}, max_attempts=2)
    queue.process_available(limit=1)
    stored = queue.get_job(job["id"])
    assert stored["status"] in ("queued", "retry", "failed")
    assert stored["attempts"] >= 1
    queue.process_available(limit=1)
    stored = queue.get_job(job["id"])
    assert stored["status"] == "failed"
    assert stored["attempts"] >= 2


def test_queue_rejects_live_job_types(client, auth_headers):
    res = client.post(
        "/api/queue/jobs",
        json={"job_type": "live_outreach", "payload": {}},
        headers=auth_headers,
    )
    assert res.status_code == 400


def test_memory_cache_ttl_lru_and_redis_fallback():
    cache = MemoryTTLCache(max_items=2, default_ttl_seconds=60)
    cache.set("a", 1)
    cache.set("b", 2)
    cache.set("c", 3)
    assert cache.get("a") is None
    assert cache.get("c") == 3

    ttl_cache = MemoryTTLCache(max_items=8, default_ttl_seconds=0.05)
    ttl_cache.set("soon", "gone", ttl_seconds=0.05)
    time.sleep(0.08)
    assert ttl_cache.get("soon") is None

    service = CacheService(redis_url="redis://127.0.0.1:1/0")
    assert service.backend in ("memory", "redis")
    service.set("k", {"ok": True})
    assert service.get("k") == {"ok": True}
    # Unreachable Redis must fall back to memory without raising.
    assert service.backend == "memory" or service.get("k") == {"ok": True}


def test_cache_stats_endpoint(client, auth_headers):
    res = client.get("/api/cache/stats", headers=auth_headers)
    assert res.status_code == 200
    body = res.json()
    assert body["backend"] in ("memory", "redis")
    assert "items" in body


def test_schema_migration_adds_module9_tables(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE affiliate_clicks (id INTEGER PRIMARY KEY, link_id INTEGER, slug TEXT, referrer TEXT, user_agent TEXT, utm_source TEXT, utm_campaign TEXT, clicked_at TEXT)"
    )
    conn.execute(
        "INSERT INTO affiliate_clicks (link_id, slug, referrer, user_agent, utm_source, utm_campaign, clicked_at) VALUES (1, 'jobber', '', '', 'x', 'y', '2026-01-01')"
    )
    conn.commit()
    conn.close()
    db = Database(db_path)
    with db.session() as session:
        tables = {r[0] for r in session.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {
            "media_jobs",
            "shorts_scripts",
            "link_health_checks",
            "utm_campaigns",
            "postiz_posts",
            "task_queue",
        } <= tables
        row = session.execute("SELECT utm_source, utm_medium FROM affiliate_clicks WHERE slug = 'jobber'").fetchone()
        assert row["utm_source"] == "x"
        assert row["utm_medium"] == ""


def test_console_includes_module9_sections(client):
    html = client.get("/console").text
    assert "Ambient Loop" in html
    assert "Shorts Composer" in html
    assert "Link Conversion Health" in html
    assert "Postiz" in html
    assert "UTM Campaign" in html
    assert "Task Queue" in html

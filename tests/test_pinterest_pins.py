"""Pinterest Pin graphics, Postiz upload/payload, and Autopilot live dispatch."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
from PIL import Image

from arme_v2.db import Database
from arme_v2.modules.pin_graphics import (
    PIN_HEIGHT,
    PIN_WIDTH,
    generate_pin_graphic,
    is_safe_pin_filename,
    resolve_pin_path,
)
from arme_v2.modules.postiz import parse_postiz_external_id


def _enable_live_pinterest(client, settings, board="1234567890123456789", integration="pin-int-1"):
    settings.postiz_api_key = "test-postiz-key"
    settings.postiz_base_url = "https://api.postiz.example.test"
    settings.postiz_dry_run = False
    settings.postiz_default_integration_id = integration
    settings.postiz_pinterest_board_id = board
    settings.postiz_default_platform = "pinterest"
    client.app.state.settings.postiz_api_key = "test-postiz-key"
    client.app.state.settings.postiz_base_url = "https://api.postiz.example.test"
    client.app.state.settings.postiz_dry_run = False
    client.app.state.settings.postiz_default_integration_id = integration
    client.app.state.settings.postiz_pinterest_board_id = board
    client.app.state.settings.postiz_default_platform = "pinterest"
    client.app.state.postiz.settings = client.app.state.settings
    client.app.state.autopilot.settings = client.app.state.settings


def test_pin_graphic_is_vertical_png(tmp_path):
    dest = tmp_path / "pin-demo.png"
    generate_pin_graphic(
        dest,
        title="Missed-call text-back for HVAC companies",
        body="Keep the next customer in the conversation with a free done-for-you setup.",
        domain="18-217-138-45.sslip.io",
    )
    assert dest.is_file()
    with Image.open(dest) as image:
        assert image.size == (PIN_WIDTH, PIN_HEIGHT)
        assert image.format == "PNG"
        assert image.mode == "RGB"


def test_pin_graphic_survives_missing_system_fonts(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "is_file", lambda self: False)
    dest = tmp_path / "pin-fallback.png"
    generate_pin_graphic(dest, title="Fallback fonts", body="Still renders a Pin card.")
    with Image.open(dest) as image:
        assert image.size == (1000, 1500)


def test_pin_filename_rejects_path_traversal(tmp_path):
    assert is_safe_pin_filename("pin-ok.png")
    assert not is_safe_pin_filename("../secret.png")
    assert not is_safe_pin_filename("pins/../../etc/passwd.png")
    assert not is_safe_pin_filename("note.txt")
    try:
        resolve_pin_path(tmp_path, "../escape.png")
        raise AssertionError("path traversal must be rejected")
    except ValueError:
        pass


def test_parse_postiz_list_and_dict_external_id():
    assert parse_postiz_external_id([{"postId": "pin-77", "integration": "abc"}]) == "pin-77"
    assert parse_postiz_external_id({"id": "postiz-99"}) == "postiz-99"
    assert parse_postiz_external_id({"postId": "postiz-88"}) == "postiz-88"
    assert parse_postiz_external_id([]) == ""


def test_upload_media_dry_run_never_hits_network(client, settings, tmp_path, monkeypatch):
    graphic = tmp_path / "pin-dry.png"
    generate_pin_graphic(graphic, title="Dry run pin", body="No network.")
    calls = []

    def boom(*_args, **_kwargs):
        calls.append(True)
        raise AssertionError("dry-run upload must not hit the network")

    monkeypatch.setattr(httpx, "post", boom)
    media = client.app.state.postiz.upload_media(graphic)
    assert media["id"] == "dry-run-pin-dry.png"
    assert media["path"].startswith("dry-run://")
    assert media["dry_run"] is True
    assert calls == []


def test_upload_media_live_posts_multipart(client, settings, tmp_path, monkeypatch):
    _enable_live_pinterest(client, settings)
    graphic = tmp_path / "pin-live.png"
    generate_pin_graphic(graphic, title="Live pin", body="Upload me.")
    calls = []

    class FakeResp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"id": "img-123", "path": "https://uploads.postiz.com/pin-live.png"}

    def fake_post(url, headers=None, files=None, timeout=None, json=None):
        calls.append({"url": url, "headers": headers, "files": files, "json": json})
        return FakeResp()

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    media = client.app.state.postiz.upload_media(graphic)
    assert media == {"id": "img-123", "path": "https://uploads.postiz.com/pin-live.png"}
    assert calls and calls[0]["url"].endswith("/public/v1/upload")
    assert calls[0]["headers"]["Authorization"] == "test-postiz-key"
    assert "file" in calls[0]["files"]


def test_live_pinterest_payload_and_list_response(client, auth_headers, settings, monkeypatch):
    _enable_live_pinterest(client, settings)
    queued = client.post(
        "/api/postiz/schedule",
        json={
            "content": "Missed calls cost HVAC shops the next job. Free setup details in the Pin.",
            "platform": "pinterest",
            "integration_id": "pin-int-1",
            "utm_campaign": "hvac-pin",
            "dry_run": False,
        },
        headers=auth_headers,
    )
    # Advanced schedule still requires governance, but live Pinterest validation
    # happens before the network call. Seed media onto the stored payload by
    # approving after we inject an uploaded image.
    assert queued.status_code in (200, 400)
    if queued.status_code == 400:
        # Live Pinterest without media is rejected with an actionable error.
        assert "uploaded Pin graphic" in queued.json()["detail"] or "misconfigured" in queued.json()["detail"]

    postiz = client.app.state.postiz
    graphic = Path(settings.data_dir) / "media" / "pins" / "pin-payload.png"
    generate_pin_graphic(graphic, title="HVAC missed calls", body="Free setup.")
    media = {"id": "img-9", "path": "https://uploads.postiz.com/pin-payload.png"}
    result = postiz.schedule_post(
        content="Missed calls cost HVAC shops the next job. " + ("x" * 600),
        platform="pinterest",
        integration_id="pin-int-1",
        utm_campaign="hvac-pin-live",
        dry_run=False,
        bypass_governance=True,
        media=[media],
        title="A" * 140,
        link="https://example.test/free-setup?utm_source=pinterest",
        board="1234567890123456789",
        settings_extra={
            "__type": "pinterest",
            "board": "1234567890123456789",
            "title": "A" * 140,
            "link": "https://example.test/free-setup?utm_source=pinterest",
            "dominant_color": "#0F172A",
        },
    )
    # In pytest, live schedule is blocked unless PYTEST_CURRENT_TEST is removed.
    # Drive the mocked live executor directly after inserting via dry-run path.
    assert result["dry_run"] is True or result["status"] in ("scheduled", "dry_run", "approval_required")

    calls = []

    class FakeResp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return [{"postId": "pin-post-55", "integration": "pin-int-1"}]

    def fake_post(url, headers=None, json=None, timeout=None, files=None):
        calls.append({"url": url, "headers": headers, "json": json, "files": files})
        return FakeResp()

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    live = postiz.schedule_post(
        content="Missed calls cost HVAC shops the next job. " + ("x" * 600),
        platform="pinterest",
        integration_id="pin-int-1",
        utm_campaign="hvac-pin-live-2",
        dry_run=False,
        bypass_governance=True,
        media=[media],
        title="A" * 140,
        link="https://example.test/free-setup?utm_source=pinterest",
        board="1234567890123456789",
        settings_extra={
            "__type": "pinterest",
            "board": "1234567890123456789",
            "title": "A" * 140,
            "link": "https://example.test/free-setup?utm_source=pinterest",
            "dominant_color": "#0F172A",
        },
    )
    assert live["posted"] is True
    assert live["external_id"] == "pin-post-55"
    assert live["approval"] is None
    assert calls and calls[0]["url"].endswith("/public/v1/posts")
    body = calls[0]["json"]
    post = body["posts"][0]
    assert post["integration"]["id"] == "pin-int-1"
    assert post["settings"]["__type"] == "pinterest"
    assert post["settings"]["board"] == "1234567890123456789"
    assert len(post["settings"]["title"]) <= 100
    assert post["settings"]["link"] == "https://example.test/free-setup?utm_source=pinterest"
    assert post["settings"]["dominant_color"] == "#0F172A"
    assert post["value"][0]["image"] == [media]
    assert len(post["value"][0]["content"]) <= 500
    stored = client.app.state.postiz.get_post(live["post"]["id"])
    assert stored["external_id"] == "pin-post-55"
    assert stored["status"] == "scheduled"


def test_live_pinterest_rejects_bad_board_and_missing_media(client, settings):
    _enable_live_pinterest(client, settings, board="board-name")
    postiz = client.app.state.postiz
    try:
        postiz.schedule_post(
            content="Need a numeric board id.",
            platform="pinterest",
            dry_run=False,
            bypass_governance=True,
            media=[{"id": "img-1", "path": "https://uploads.postiz.com/a.png"}],
            board="board-name",
        )
        raise AssertionError("non-numeric board must fail")
    except ValueError as exc:
        assert "digits only" in str(exc)

    _enable_live_pinterest(client, settings, board="12345")
    try:
        postiz.schedule_post(
            content="Need an uploaded graphic.",
            platform="pinterest",
            dry_run=False,
            bypass_governance=True,
            media=[],
            board="12345",
        )
        raise AssertionError("missing media must fail")
    except ValueError as exc:
        assert "uploaded Pin graphic" in str(exc)


def test_autopilot_approve_live_pinterest_skips_second_governance(
    client, auth_headers, settings, monkeypatch
):
    _enable_live_pinterest(client, settings)
    client.post("/api/autopilot/config", json={"daily_posts": 5}, headers=auth_headers)
    ran = client.post("/api/autopilot/run", json={"focus": "highlevel"}, headers=auth_headers)
    assert ran.status_code == 200, ran.text
    approval_id = ran.json()["approval"]["id"]
    tracked = ran.json()["approval"]["payload"]["tracked_url"]
    assert "utm_source=pinterest" in tracked

    calls = []

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload
            self.status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    def fake_post(url, headers=None, json=None, timeout=None, files=None):
        calls.append({"url": url, "headers": headers, "json": json, "files": files})
        if url.endswith("/public/v1/upload"):
            return FakeResp({"id": "img-live", "path": "https://uploads.postiz.com/pin.png"})
        return FakeResp([{"postId": "pin-live-1", "integration": "pin-int-1"}])

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    decided = client.post(
        f"/api/autopilot/approvals/{approval_id}/decide",
        json={"decision": "approve"},
        headers=auth_headers,
    )
    assert decided.status_code == 200, decided.text
    body = decided.json()
    assert body["approval"]["status"] == "executed"
    dispatch = body["dispatch"]
    assert dispatch["posted"] is True
    assert dispatch["dry_run"] is False
    assert dispatch["external_id"] == "pin-live-1"
    assert dispatch["approval"] is None

    urls = [c["url"] for c in calls]
    assert any(u.endswith("/public/v1/upload") for u in urls)
    post_call = next(c for c in calls if c["url"].endswith("/public/v1/posts"))
    payload = post_call["json"]["posts"][0]
    assert payload["integration"]["id"] == "pin-int-1"
    assert payload["settings"]["__type"] == "pinterest"
    assert payload["settings"]["board"] == "1234567890123456789"
    assert payload["settings"]["link"] == tracked
    assert payload["value"][0]["image"][0]["id"] == "img-live"
    assert len(payload["settings"]["title"]) <= 100
    assert post_call["headers"]["Authorization"] == "test-postiz-key"

    db = Database(settings.db_path)
    with db.session() as conn:
        actions = [
            r["action_type"]
            for r in conn.execute("SELECT action_type FROM approvals").fetchall()
        ]
    assert "postiz_schedule_post" not in actions
    assert actions.count("autopilot_dispatch_post") == 1

    overview = client.get("/api/overview", headers=auth_headers)
    assert "test-postiz-key" not in json.dumps(overview.json())
    summary = client.get("/api/autopilot/summary", headers=auth_headers).json()
    assert summary["postiz"]["mode_label"] == "Postiz: Live (Pinterest)"
    assert "test-postiz-key" not in json.dumps(summary)


def test_autopilot_media_endpoint_blocks_traversal(client, auth_headers):
    bad = client.get("/api/autopilot/media/../secret.png", headers=auth_headers)
    assert bad.status_code in (400, 404)
    nested = client.get("/api/autopilot/media/foo/bar.png", headers=auth_headers)
    assert nested.status_code in (400, 404, 405)
    missing = client.get("/api/autopilot/media/pin-missing.png", headers=auth_headers)
    assert missing.status_code == 404


def test_load_settings_reads_pinterest_defaults(tmp_path, monkeypatch):
    from arme_v2.config import load_settings

    monkeypatch.setenv("ARME_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("POSTIZ_DEFAULT_INTEGRATION_ID", "int-42")
    monkeypatch.setenv("POSTIZ_PINTEREST_BOARD_ID", "998877")
    monkeypatch.setenv("POSTIZ_DEFAULT_PLATFORM", "pinterest")
    monkeypatch.setenv("POSTIZ_API_KEY", "super-secret-postiz-key")
    settings = load_settings()
    assert settings.postiz_default_integration_id == "int-42"
    assert settings.postiz_pinterest_board_id == "998877"
    assert settings.postiz_default_platform == "pinterest"
    public = settings.public_summary()
    dumped = json.dumps(public)
    assert "super-secret-postiz-key" not in dumped
    assert "postiz_api_key" not in public
    assert public["postiz_default_integration_configured"] is True
    assert public["postiz_pinterest_board_configured"] is True

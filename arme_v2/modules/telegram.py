"""Lightweight Telegram alert notifier.

No-ops when TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is unset. Never performs a
real network call in dry-run or pytest/test mode.
"""

from __future__ import annotations

import os
from typing import Any

import httpx

from ..config import Settings
from ..db import Database, utc_now
from ..logging_utils import get_logger

log = get_logger("arme_v2.telegram")


class TelegramNotifier:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    @property
    def configured(self) -> bool:
        return bool(self.settings.telegram_bot_token and self.settings.telegram_chat_id)

    def network_allowed(self) -> bool:
        if not self.configured:
            return False
        if self.settings.telegram_dry_run:
            return False
        if os.getenv("PYTEST_CURRENT_TEST"):
            return False
        if os.getenv("ARME_TESTING", "").lower() in ("1", "true", "yes"):
            return False
        return True

    def notify(self, kind: str, message: str) -> dict[str, Any]:
        text = (message or "").strip()
        if not text:
            return {"sent": False, "status": "skipped", "reason": "empty_message"}
        if not self.configured:
            self._record(kind, text, "noop", "")
            return {"sent": False, "status": "noop", "reason": "telegram_unconfigured"}
        if not self.network_allowed():
            self._record(kind, text, "dry_run", "")
            return {"sent": False, "status": "dry_run", "reason": "dry_run_or_test_mode"}

        url = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/sendMessage"
        try:
            resp = httpx.post(
                url,
                json={"chat_id": self.settings.telegram_chat_id, "text": text[:3500]},
                timeout=10.0,
            )
            resp.raise_for_status()
            self._record(kind, text, "sent", "")
            return {"sent": True, "status": "sent"}
        except Exception as exc:
            self._record(kind, text, "failed", str(exc)[:300])
            log.warning("Telegram alert failed", extra={"extra_fields": {"kind": kind, "error": str(exc)}})
            return {"sent": False, "status": "failed", "error": str(exc)}

    def list_alerts(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM telegram_alerts ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def _record(self, kind: str, message: str, status: str, error: str) -> None:
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO telegram_alerts (kind, message, status, error, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (kind, message, status, error, utc_now()),
            )

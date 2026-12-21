"""Persistent per-module on/off toggles stored in SQLite."""

from __future__ import annotations

from typing import Any

from ..db import Database, utc_now

TOGGLEABLE_MODULES = (
    "outreach",
    "local_sweep",
    "niche_builder",
    "supply_drop",
    "affiliate",
    "crew",
    "media_factory",
    "shorts_composer",
)


class ModuleDisabledError(RuntimeError):
    """Raised when an operator action targets a paused module."""

    def __init__(self, module: str) -> None:
        self.module = module
        super().__init__(f"Module '{module}' is disabled")


class ModuleToggleService:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.ensure_defaults()

    def ensure_defaults(self) -> None:
        now = utc_now()
        with self.db.session() as conn:
            for module in TOGGLEABLE_MODULES:
                conn.execute(
                    """
                    INSERT INTO module_toggles (module, enabled, updated_at)
                    VALUES (?, 1, ?)
                    ON CONFLICT(module) DO NOTHING
                    """,
                    (module, now),
                )

    def list_toggles(self) -> list[dict[str, Any]]:
        self.ensure_defaults()
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT module, enabled, updated_at FROM module_toggles ORDER BY module ASC"
            ).fetchall()
        return [
            {"module": r["module"], "enabled": bool(r["enabled"]), "updated_at": r["updated_at"]}
            for r in rows
        ]

    def is_enabled(self, module: str) -> bool:
        if module not in TOGGLEABLE_MODULES:
            return True
        with self.db.session() as conn:
            row = conn.execute(
                "SELECT enabled FROM module_toggles WHERE module = ?",
                (module,),
            ).fetchone()
        if row is None:
            return True
        return bool(row["enabled"])

    def set_enabled(self, module: str, enabled: bool) -> dict[str, Any]:
        if module not in TOGGLEABLE_MODULES:
            raise ValueError(
                "module must be one of: " + ", ".join(TOGGLEABLE_MODULES)
            )
        now = utc_now()
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO module_toggles (module, enabled, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(module) DO UPDATE SET
                    enabled=excluded.enabled,
                    updated_at=excluded.updated_at
                """,
                (module, 1 if enabled else 0, now),
            )
        return {"module": module, "enabled": bool(enabled), "updated_at": now}

    def require_enabled(self, module: str) -> None:
        if not self.is_enabled(module):
            raise ModuleDisabledError(module)

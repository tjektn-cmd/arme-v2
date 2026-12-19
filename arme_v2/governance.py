"""Human-in-the-loop Governance & Approval Gate for ARME v2.

Every money-moving action, live outreach batch, or public publish must pass through
this gate: it creates a 'pending' approval record in SQLite and blocks execution
until explicitly approved via the Console UI or API.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from .config import Settings
from .db import Database, utc_now
from .logging_utils import get_logger

log = get_logger("arme_v2.governance")

ExecutorFn = Callable[[dict[str, Any], str], dict[str, Any]]


class GovernanceGate:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self._executors: dict[str, ExecutorFn] = {}
        self._approval_hooks: list[Callable[[dict[str, Any]], None]] = []

    def add_approval_hook(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self._approval_hooks.append(fn)

    def register_executor(self, action_type: str, fn: ExecutorFn) -> None:
        self._executors[action_type] = fn

    def daily_spend_usd(self) -> float:
        day_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self.db.session() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0.0) AS total FROM spend_ledger WHERE created_at LIKE ?",
                (f"{day_prefix}%",),
            ).fetchone()
            return float(row["total"]) if row else 0.0

    def record_spend(self, module: str, description: str, amount_usd: float, approval_id: str | None = None) -> None:
        if amount_usd <= 0:
            return
        with self.db.session() as conn:
            conn.execute(
                "INSERT INTO spend_ledger (module, description, amount_usd, approval_id, created_at) VALUES (?, ?, ?, ?, ?)",
                (module, description, float(amount_usd), approval_id, utc_now()),
            )

    def request_approval(
        self,
        action_type: str,
        module: str,
        summary: str,
        payload: dict[str, Any],
        estimated_cost_usd: float = 0.0,
    ) -> dict[str, Any]:
        approval_id = f"apr_{uuid.uuid4().hex[:12]}"
        now = utc_now()
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO approvals
                    (id, action_type, module, summary, payload_json, estimated_cost_usd, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (approval_id, action_type, module, summary, json.dumps(payload), float(estimated_cost_usd), now),
            )
        log.info(
            "Approval requested",
            extra={"extra_fields": {"approval_id": approval_id, "action_type": action_type, "module": module}},
        )
        approval = self.get_approval(approval_id)
        for hook in self._approval_hooks:
            try:
                hook(approval or {})
            except Exception as exc:
                log.warning("Approval hook failed", extra={"extra_fields": {"error": str(exc)}})
        return approval  # type: ignore[return-value]

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
            return self._row_to_dict(row) if row else None

    def list_approvals(self, status_filter: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            if status_filter:
                rows = conn.execute(
                    "SELECT * FROM approvals WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status_filter, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM approvals ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def approve_and_execute(self, approval_id: str, note: str = "") -> dict[str, Any]:
        item = self.get_approval(approval_id)
        if not item:
            raise KeyError(f"Approval {approval_id} not found")
        if item["status"] != "pending":
            raise ValueError(f"Approval {approval_id} is already '{item['status']}'")

        est_cost = float(item["estimated_cost_usd"])
        current_spend = self.daily_spend_usd()
        if est_cost > 0 and (current_spend + est_cost) > self.settings.daily_spend_cap_usd:
            raise ValueError(
                f"Daily spend cap exceeded: current USD {current_spend:.2f} + USD {est_cost:.2f} > "
                f"cap USD {self.settings.daily_spend_cap_usd:.2f}"
            )

        executor = self._executors.get(item["action_type"])
        if not executor:
            raise RuntimeError(f"No executor registered for action_type '{item['action_type']}'")

        now = utc_now()
        try:
            result = executor(item["payload"], approval_id)
            if est_cost > 0:
                self.record_spend(item["module"], item["summary"], est_cost, approval_id)
            new_status = "executed"
        except Exception as exc:
            result = {"error": str(exc)}
            new_status = "failed"
            log.error(
                "Approved action failed",
                extra={"extra_fields": {"approval_id": approval_id, "error": str(exc)}},
            )

        with self.db.session() as conn:
            conn.execute(
                """
                UPDATE approvals
                SET status = ?, decision_note = ?, result_json = ?, decided_at = ?
                WHERE id = ?
                """,
                (new_status, note, json.dumps(result, default=str), now, approval_id),
            )
        return self.get_approval(approval_id)  # type: ignore[return-value]

    def reject(self, approval_id: str, note: str = "") -> dict[str, Any]:
        item = self.get_approval(approval_id)
        if not item:
            raise KeyError(f"Approval {approval_id} not found")
        if item["status"] != "pending":
            raise ValueError(f"Approval {approval_id} is already '{item['status']}'")

        with self.db.session() as conn:
            conn.execute(
                """
                UPDATE approvals
                SET status = 'rejected', decision_note = ?, decided_at = ?
                WHERE id = ?
                """,
                (note, utc_now(), approval_id),
            )
        log.info("Approval rejected", extra={"extra_fields": {"approval_id": approval_id}})
        return self.get_approval(approval_id)  # type: ignore[return-value]

    @staticmethod
    def _row_to_dict(row: Any) -> dict[str, Any]:
        return {
            "id": row["id"],
            "action_type": row["action_type"],
            "module": row["module"],
            "summary": row["summary"],
            "payload": json.loads(row["payload_json"]),
            "estimated_cost_usd": float(row["estimated_cost_usd"]),
            "status": row["status"],
            "decision_note": row["decision_note"],
            "result": json.loads(row["result_json"]) if row["result_json"] else {},
            "created_at": row["created_at"],
            "decided_at": row["decided_at"],
        }

"""Outreach — Honest, compliance-first email module with hard safety caps.

Upgraded from OG ARME's claude-outreach_service.py:
- Honest, transparent copy (zero fake vulnerability-scan hooks)
- Simulated (dry_run=True) by default
- Hard MAX_BATCH_SIZE = 10 cap enforced regardless of input size
- Live sends (dry_run=False) NEVER execute directly; they create a pending approval
  in GovernanceGate and only send after explicit human approval.
"""

from __future__ import annotations

import smtplib
from email.mime.text import MIMEText
from typing import Any

from ..config import Settings
from ..db import Database, utc_now
from ..governance import GovernanceGate
from ..logging_utils import get_logger

log = get_logger("arme_v2.outreach")

MAX_BATCH_SIZE = 10


def build_honest_pitch(name: str, website: str = "", offer: str = "") -> dict[str, str]:
    """Honest, non-alarming outreach copy."""
    site_line = f"I came across {name}" + (f" ({website})" if website else "") + "."
    offer_line = offer or (
        "I build lightweight storefronts and web tools for small businesses, "
        "and I'm happy to share a quick, free mockup if it would be useful — no strings attached."
    )
    body = "\n\n".join([
        f"Hi {name} team,",
        f"{site_line} {offer_line}",
        "If it's not a fit right now, no worries at all — feel free to ignore this.",
        "Best,\nThomas",
    ])
    return {"subject": f"Quick idea for {name}", "body": body}


class OutreachService:
    def __init__(self, db: Database, settings: Settings, gate: GovernanceGate) -> None:
        self.db = db
        self.settings = settings
        self.gate = gate
        self.gate.register_executor("live_outreach", self._execute_approved_live_batch)

    def send_batch(
        self,
        recipients: list[dict[str, Any]],
        dry_run: bool = True,
        offer: str = "",
    ) -> dict[str, Any]:
        capped_recipients = recipients[:MAX_BATCH_SIZE]
        truncated = max(0, len(recipients) - MAX_BATCH_SIZE)

        prepared: list[dict[str, str]] = []
        for item in capped_recipients:
            to_addr = str(item.get("to", "")).strip()
            if not to_addr:
                continue
            name = str(item.get("name") or to_addr.split("@")[0])
            website = str(item.get("website", ""))
            pitch = build_honest_pitch(name, website=website, offer=offer)
            prepared.append(
                {
                    "to": to_addr,
                    "name": name,
                    "subject": pitch["subject"],
                    "body": pitch["body"],
                }
            )

        if not dry_run:
            # Governance gate: live outreach NEVER sends without explicit human approval.
            approval = self.gate.request_approval(
                action_type="live_outreach",
                module="outreach",
                summary=f"Send LIVE outreach batch to {len(prepared)} recipient(s) (cap {MAX_BATCH_SIZE})",
                payload={"messages": prepared},
                estimated_cost_usd=0.0,
            )
            return {
                "status": "approval_required",
                "mode": "live",
                "queued_count": len(prepared),
                "capped_at": MAX_BATCH_SIZE,
                "truncated_count": truncated,
                "approval": approval,
            }

        results = []
        for msg in prepared:
            self._log_send(msg["to"], msg["name"], msg["subject"], mode="dry_run", status="simulated", approval_id=None)
            results.append(
                {
                    "to": msg["to"],
                    "name": msg["name"],
                    "subject": msg["subject"],
                    "sent": False,
                    "dry_run": True,
                    "preview": msg["body"][:220],
                }
            )

        return {
            "status": "simulated",
            "mode": "dry_run",
            "processed": len(results),
            "capped_at": MAX_BATCH_SIZE,
            "truncated_count": truncated,
            "results": results,
        }

    def _execute_approved_live_batch(self, payload: dict[str, Any], approval_id: str) -> dict[str, Any]:
        messages = list(payload.get("messages", []))[:MAX_BATCH_SIZE]
        results = []
        for msg in messages:
            res = self._deliver_smtp(msg["to"], msg["subject"], msg["body"])
            self._log_send(
                msg["to"],
                msg.get("name", ""),
                msg["subject"],
                mode="live",
                status="sent" if res["sent"] else "failed",
                approval_id=approval_id,
                error=res.get("error", ""),
            )
            results.append(res)
        return {"processed": len(results), "capped_at": MAX_BATCH_SIZE, "results": results}

    def _deliver_smtp(self, to_addr: str, subject: str, body: str) -> dict[str, Any]:
        if not (self.settings.smtp_host and self.settings.smtp_user and self.settings.smtp_pass):
            return {"to": to_addr, "sent": False, "error": "SMTP credentials not configured"}
        try:
            mime = MIMEText(body)
            mime["Subject"] = subject
            mime["From"] = self.settings.smtp_from or self.settings.smtp_user
            mime["To"] = to_addr
            with smtplib.SMTP(self.settings.smtp_host, self.settings.smtp_port, timeout=15) as server:
                server.starttls()
                server.login(self.settings.smtp_user, self.settings.smtp_pass)
                server.sendmail(mime["From"], [to_addr], mime.as_string())
            return {"to": to_addr, "sent": True}
        except Exception as exc:
            return {"to": to_addr, "sent": False, "error": str(exc)}

    def _log_send(
        self,
        recipient: str,
        recipient_name: str,
        subject: str,
        mode: str,
        status: str,
        approval_id: str | None,
        error: str = "",
    ) -> None:
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO outreach_logs
                    (recipient, recipient_name, subject, mode, status, approval_id, error, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (recipient, recipient_name, subject, mode, status, approval_id, error, utc_now()),
            )

    def list_logs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute("SELECT * FROM outreach_logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def status(self) -> dict[str, Any]:
        with self.db.session() as conn:
            total = conn.execute("SELECT COUNT(*) FROM outreach_logs").fetchone()[0]
        return {
            "module": "outreach",
            "healthy": True,
            "default_dry_run": True,
            "max_batch_size": MAX_BATCH_SIZE,
            "smtp_configured": bool(self.settings.smtp_host and self.settings.smtp_user and self.settings.smtp_pass),
            "logs_count": int(total),
        }

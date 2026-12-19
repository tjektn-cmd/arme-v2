"""Outreach — Honest, compliance-first email module with hard safety caps.

Upgraded from OG ARME's claude-outreach_service.py:
- Honest, transparent copy (zero fake vulnerability-scan hooks)
- Simulated (dry_run=True) by default
- Hard MAX_BATCH_SIZE = 10 cap enforced regardless of input size
- Live sends (dry_run=False) NEVER execute directly; they create a pending approval
  in GovernanceGate and only send after explicit human approval.
- Suppression list, unsubscribe footer, and skip of already-contacted recipients
"""

from __future__ import annotations

import hashlib
import hmac
import smtplib
from email.mime.text import MIMEText
from typing import Any
from urllib.parse import quote

from ..config import Settings
from ..db import Database, utc_now
from ..governance import GovernanceGate
from ..logging_utils import get_logger

log = get_logger("arme_v2.outreach")

MAX_BATCH_SIZE = 10
CONTACTED_LOG_STATUSES = ("simulated", "sent")


def normalize_email(value: str) -> str:
    return (value or "").strip().lower()


def unsubscribe_token(secret: str, email: str) -> str:
    return hmac.new(
        (secret or "").encode("utf-8"),
        normalize_email(email).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_unsubscribe_token(secret: str, email: str, token: str) -> bool:
    if not secret or not email or not token:
        return False
    expected = unsubscribe_token(secret, email)
    return hmac.compare_digest(expected, token.strip())


def build_honest_pitch(
    name: str,
    website: str = "",
    offer: str = "",
    *,
    unsubscribe_url: str = "",
    physical_address: str = "",
) -> dict[str, str]:
    """Honest, non-alarming outreach copy with a compliance footer."""
    site_line = f"I came across {name}" + (f" ({website})" if website else "") + "."
    offer_line = offer or (
        "I build lightweight storefronts and web tools for small businesses, "
        "and I'm happy to share a quick, free mockup if it would be useful — no strings attached."
    )
    footer_lines = [
        "If it's not a fit right now, no worries at all — feel free to ignore this.",
        "Best,\nThomas",
    ]
    if unsubscribe_url:
        footer_lines.append(f"To unsubscribe from future messages, visit: {unsubscribe_url}")
    else:
        footer_lines.append("To unsubscribe from future messages, reply with UNSUBSCRIBE.")
    if physical_address:
        footer_lines.append(physical_address)
    body = "\n\n".join([
        f"Hi {name} team,",
        f"{site_line} {offer_line}",
        *footer_lines,
    ])
    return {"subject": f"Quick idea for {name}", "body": body}


class OutreachService:
    def __init__(self, db: Database, settings: Settings, gate: GovernanceGate) -> None:
        self.db = db
        self.settings = settings
        self.gate = gate
        self.gate.register_executor("live_outreach", self._execute_approved_live_batch)
        self.gate.register_executor("queued_outreach", self._execute_queued_outreach)

    def _unsubscribe_url(self, email: str) -> str:
        base = (self.settings.public_base_url or "").rstrip("/")
        token = unsubscribe_token(self.settings.api_token, email)
        return f"{base}/unsubscribe?email={quote(normalize_email(email))}&token={token}"

    def is_suppressed(self, email: str) -> bool:
        addr = normalize_email(email)
        if not addr:
            return False
        with self.db.session() as conn:
            row = conn.execute(
                "SELECT email FROM outreach_suppressions WHERE email = ?",
                (addr,),
            ).fetchone()
            return row is not None

    def already_contacted(self, email: str) -> bool:
        addr = normalize_email(email)
        if not addr:
            return False
        placeholders = ",".join("?" for _ in CONTACTED_LOG_STATUSES)
        with self.db.session() as conn:
            row = conn.execute(
                f"""
                SELECT id FROM outreach_logs
                WHERE lower(recipient) = ? AND status IN ({placeholders})
                LIMIT 1
                """,
                (addr, *CONTACTED_LOG_STATUSES),
            ).fetchone()
            return row is not None

    def add_suppression(self, email: str, reason: str = "", source: str = "operator") -> dict[str, Any]:
        addr = normalize_email(email)
        if "@" not in addr or len(addr) < 3:
            raise ValueError("A valid email address is required")
        now = utc_now()
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO outreach_suppressions (email, reason, source, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    reason=excluded.reason,
                    source=excluded.source
                """,
                (addr, reason or "", source or "operator", now),
            )
        return self.get_suppression(addr)  # type: ignore[return-value]

    def get_suppression(self, email: str) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute(
                "SELECT * FROM outreach_suppressions WHERE email = ?",
                (normalize_email(email),),
            ).fetchone()
            return dict(row) if row else None

    def list_suppressions(self, limit: int = 200) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM outreach_suppressions ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def remove_suppression(self, email: str) -> bool:
        with self.db.session() as conn:
            cur = conn.execute(
                "DELETE FROM outreach_suppressions WHERE email = ?",
                (normalize_email(email),),
            )
            return cur.rowcount > 0

    def send_batch(
        self,
        recipients: list[dict[str, Any]],
        dry_run: bool = True,
        offer: str = "",
    ) -> dict[str, Any]:
        skipped: list[dict[str, str]] = []
        eligible: list[dict[str, Any]] = []
        seen: set[str] = set()

        for item in recipients:
            to_addr = normalize_email(str(item.get("to", "")))
            if not to_addr:
                skipped.append({"to": "", "reason": "missing_email"})
                continue
            if to_addr in seen:
                skipped.append({"to": to_addr, "reason": "duplicate_in_batch"})
                continue
            seen.add(to_addr)
            if self.is_suppressed(to_addr):
                skipped.append({"to": to_addr, "reason": "suppressed"})
                continue
            if self.already_contacted(to_addr):
                skipped.append({"to": to_addr, "reason": "already_contacted"})
                continue
            eligible.append({**item, "to": to_addr})

        capped_recipients = eligible[:MAX_BATCH_SIZE]
        truncated = max(0, len(eligible) - MAX_BATCH_SIZE)

        prepared: list[dict[str, Any]] = []
        for item in capped_recipients:
            to_addr = str(item.get("to", "")).strip()
            name = str(item.get("name") or to_addr.split("@")[0])
            website = str(item.get("website", ""))
            pitch = build_honest_pitch(
                name,
                website=website,
                offer=offer,
                unsubscribe_url=self._unsubscribe_url(to_addr),
                physical_address=self.settings.outreach_physical_address,
            )
            prepared.append(
                {
                    "to": to_addr,
                    "name": name,
                    "subject": pitch["subject"],
                    "body": pitch["body"],
                    "lead_id": item.get("lead_id"),
                }
            )

        skip_summary = {
            "skipped": skipped,
            "skipped_count": len(skipped),
        }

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
                **skip_summary,
            }

        results = []
        for msg in prepared:
            self._log_send(msg["to"], msg["name"], msg["subject"], mode="dry_run", status="simulated", approval_id=None)
            self._mark_lead_contacted(msg.get("lead_id"))
            results.append(
                {
                    "to": msg["to"],
                    "name": msg["name"],
                    "subject": msg["subject"],
                    "sent": False,
                    "dry_run": True,
                    "preview": msg["body"][:220],
                    "body": msg["body"],
                }
            )

        return {
            "status": "simulated",
            "mode": "dry_run",
            "processed": len(results),
            "capped_at": MAX_BATCH_SIZE,
            "truncated_count": truncated,
            "results": results,
            **skip_summary,
        }

    def queue_governed_drafts(
        self,
        messages: list[dict[str, Any]],
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Queue prepared outreach drafts for Governance review. Never sends immediately."""
        skipped: list[dict[str, str]] = []
        eligible: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in messages:
            to_addr = normalize_email(str(item.get("to", "")))
            if not to_addr:
                skipped.append({"to": "", "reason": "missing_email"})
                continue
            if to_addr in seen:
                skipped.append({"to": to_addr, "reason": "duplicate_in_batch"})
                continue
            seen.add(to_addr)
            if self.is_suppressed(to_addr):
                skipped.append({"to": to_addr, "reason": "suppressed"})
                continue
            if self.already_contacted(to_addr):
                skipped.append({"to": to_addr, "reason": "already_contacted"})
                continue
            eligible.append({**item, "to": to_addr})

        capped = eligible[:MAX_BATCH_SIZE]
        truncated = max(0, len(eligible) - MAX_BATCH_SIZE)
        prepared = []
        for item in capped:
            prepared.append(
                {
                    "to": item["to"],
                    "name": str(item.get("name") or item["to"].split("@")[0]),
                    "subject": str(item.get("subject") or ""),
                    "body": str(item.get("body") or ""),
                    "lead_id": item.get("lead_id"),
                    "preview_url": item.get("preview_url") or "",
                }
            )

        if not prepared:
            return {
                "status": "skipped",
                "mode": "dry_run" if dry_run else "live",
                "queued_count": 0,
                "capped_at": MAX_BATCH_SIZE,
                "truncated_count": truncated,
                "skipped": skipped,
                "skipped_count": len(skipped),
                "approval": None,
            }

        approval = self.gate.request_approval(
            action_type="queued_outreach",
            module="outreach",
            summary=(
                f"Review {'dry-run' if dry_run else 'LIVE'} outreach drafts for "
                f"{len(prepared)} recipient(s) (cap {MAX_BATCH_SIZE})"
            ),
            payload={"messages": prepared, "dry_run": bool(dry_run)},
            estimated_cost_usd=0.0,
        )
        return {
            "status": "approval_required",
            "mode": "dry_run" if dry_run else "live",
            "queued_count": len(prepared),
            "capped_at": MAX_BATCH_SIZE,
            "truncated_count": truncated,
            "approval": approval,
            "skipped": skipped,
            "skipped_count": len(skipped),
            "drafts": [
                {"to": m["to"], "subject": m["subject"], "preview_url": m.get("preview_url", "")}
                for m in prepared
            ],
        }

    def _execute_queued_outreach(self, payload: dict[str, Any], approval_id: str) -> dict[str, Any]:
        dry_run = bool(payload.get("dry_run", True))
        messages = list(payload.get("messages", []))[:MAX_BATCH_SIZE]
        if not dry_run:
            return self._execute_approved_live_batch({"messages": messages}, approval_id)

        results = []
        for msg in messages:
            to_addr = normalize_email(msg.get("to", ""))
            if self.is_suppressed(to_addr):
                self._log_send(
                    to_addr,
                    msg.get("name", ""),
                    msg.get("subject", ""),
                    mode="dry_run",
                    status="skipped_suppressed",
                    approval_id=approval_id,
                    error="recipient is on the suppression list",
                )
                results.append({"to": to_addr, "sent": False, "error": "suppressed"})
                continue
            self._log_send(
                to_addr,
                msg.get("name", ""),
                msg.get("subject", ""),
                mode="dry_run",
                status="simulated",
                approval_id=approval_id,
            )
            self._mark_lead_contacted(msg.get("lead_id"))
            results.append({"to": to_addr, "sent": False, "dry_run": True})
        return {"processed": len(results), "mode": "dry_run", "results": results}

    def send_from_leads(
        self,
        leads: list[dict[str, Any]],
        dry_run: bool = True,
        offer: str = "",
    ) -> dict[str, Any]:
        recipients: list[dict[str, Any]] = []
        missing_email: list[dict[str, Any]] = []
        for lead in leads:
            email = normalize_email(str(lead.get("email") or ""))
            if not email:
                missing_email.append({"lead_id": lead.get("id"), "reason": "missing_email"})
                continue
            status = str(lead.get("status") or "new")
            if status != "new":
                missing_email.append({"lead_id": lead.get("id"), "reason": "already_contacted", "status": status})
                continue
            recipients.append(
                {
                    "to": email,
                    "name": lead.get("name") or email,
                    "website": lead.get("website") or "",
                    "lead_id": lead.get("id"),
                }
            )
        result = self.send_batch(recipients, dry_run=dry_run, offer=offer)
        result["leads_skipped"] = missing_email
        result["leads_skipped_count"] = len(missing_email)
        return result

    def _mark_lead_contacted(self, lead_id: Any) -> None:
        if lead_id is None or lead_id == "":
            return
        with self.db.session() as conn:
            conn.execute(
                "UPDATE leads SET status = 'contacted' WHERE id = ? AND status = 'new'",
                (int(lead_id),),
            )

    def _execute_approved_live_batch(self, payload: dict[str, Any], approval_id: str) -> dict[str, Any]:
        messages = list(payload.get("messages", []))[:MAX_BATCH_SIZE]
        results = []
        for msg in messages:
            to_addr = normalize_email(msg.get("to", ""))
            if self.is_suppressed(to_addr):
                self._log_send(
                    to_addr,
                    msg.get("name", ""),
                    msg.get("subject", ""),
                    mode="live",
                    status="skipped_suppressed",
                    approval_id=approval_id,
                    error="recipient is on the suppression list",
                )
                results.append({"to": to_addr, "sent": False, "error": "suppressed"})
                continue
            res = self._deliver_smtp(to_addr, msg["subject"], msg["body"])
            self._log_send(
                to_addr,
                msg.get("name", ""),
                msg["subject"],
                mode="live",
                status="sent" if res["sent"] else "failed",
                approval_id=approval_id,
                error=res.get("error", ""),
            )
            if res.get("sent"):
                self._mark_lead_contacted(msg.get("lead_id"))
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
            suppressed = conn.execute("SELECT COUNT(*) FROM outreach_suppressions").fetchone()[0]
        return {
            "module": "outreach",
            "healthy": True,
            "default_dry_run": True,
            "max_batch_size": MAX_BATCH_SIZE,
            "smtp_configured": bool(self.settings.smtp_host and self.settings.smtp_user and self.settings.smtp_pass),
            "logs_count": int(total),
            "suppressions_count": int(suppressed),
            "physical_address_configured": bool(self.settings.outreach_physical_address),
        }

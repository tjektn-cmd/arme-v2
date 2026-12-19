"""Per-lead deposit and service payment requests tied to Supply Drop orders."""

from __future__ import annotations

import uuid
from typing import Any

from ..db import Database
from ..logging_utils import get_logger
from .local_sweep import LocalSweepService
from .revenue import RevenueService
from .supply_drop import SupplyDropService

log = get_logger("arme_v2.deposits")

DEPOSIT_KINDS = ("deposit", "service")


class DepositService:
    def __init__(
        self,
        db: Database,
        supply_drop: SupplyDropService,
        local_sweep: LocalSweepService,
        revenue: RevenueService,
    ) -> None:
        self.db = db
        self.supply_drop = supply_drop
        self.local_sweep = local_sweep
        self.revenue = revenue
        self.supply_drop.add_paid_hook(self._on_order_paid)

    def create_request(
        self,
        lead_id: int,
        amount_usd: float,
        description: str = "",
        kind: str = "deposit",
        provider: str | None = None,
        dry_run: bool = True,
        currency: str = "usd",
    ) -> dict[str, Any]:
        lead = self.local_sweep.get_lead(int(lead_id))
        if not lead:
            raise KeyError(f"Lead {lead_id} not found")
        kind_key = (kind or "deposit").strip().lower()
        if kind_key not in DEPOSIT_KINDS:
            raise ValueError("kind must be 'deposit' or 'service'")
        try:
            amount = round(float(amount_usd), 2)
        except (TypeError, ValueError) as exc:
            raise ValueError("amount_usd must be a number") from exc
        if amount <= 0:
            raise ValueError("amount_usd must be greater than 0")

        label = (description or "").strip() or (
            f"{'Service payment' if kind_key == 'service' else 'Deposit'} for {lead['name']}"
        )
        sku = f"DEP-{int(lead_id)}-{uuid.uuid4().hex[:8].upper()}"
        self.supply_drop.register_product(
            name=label,
            price_usd=amount,
            supplier="ARME operator",
            category="lead-payment",
            description=f"{kind_key} request for lead {lead_id}",
            sku=sku,
        )
        return self.supply_drop.create_order(
            sku=sku,
            provider=provider,
            dry_run=dry_run,
            currency=currency,
            lead_id=int(lead_id),
            order_kind=kind_key,
        )

    def list_deposits(self, lead_id: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return self.supply_drop.list_lead_orders(lead_id=lead_id, limit=limit)

    def status_for_lead(self, lead_id: int) -> dict[str, Any]:
        orders = self.list_deposits(lead_id=int(lead_id), limit=20)
        if not orders:
            return {"deposit_status": "none", "deposit_orders": []}
        if any(o.get("status") == "paid" for o in orders):
            status = "paid"
        elif any(o.get("mode") == "live" for o in orders):
            status = "requested"
        else:
            status = "simulated"
        return {"deposit_status": status, "deposit_orders": orders}

    def attach_status(self, leads: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for lead in leads:
            extra = self.status_for_lead(int(lead["id"]))
            out.append({**lead, **extra})
        return out

    def _on_order_paid(self, order: dict[str, Any]) -> None:
        lead_id = order.get("lead_id")
        kind = str(order.get("order_kind") or "product")
        if lead_id in (None, "") or kind not in DEPOSIT_KINDS:
            return
        if str(order.get("status") or "") != "paid":
            return
        self.fulfill_paid_order(order)

    def fulfill_paid_order(self, order: dict[str, Any]) -> dict[str, Any]:
        lead_id = int(order["lead_id"])
        lead = self.local_sweep.get_lead(lead_id)
        if not lead:
            raise KeyError(f"Lead {lead_id} not found")

        kind = str(order.get("order_kind") or "deposit")
        revenue_kind = "service_payment" if kind == "service" else "deposit"
        entry = self.revenue.log_entry(
            amount_usd=float(order["amount_usd"]),
            kind=revenue_kind,
            description=f"Verified {kind} payment for lead {lead_id} ({order.get('product_name') or ''})".strip(),
            lead_id=lead_id,
            order_id=str(order["order_id"]),
            occurred_at=str(order.get("paid_at") or ""),
        )

        previous_status = str(lead.get("status") or "new")
        notes = str(lead.get("notes") or "")
        marker = (
            f"Paid {kind} order {order['order_id']} for USD {float(order['amount_usd']):.2f}; "
            f"status {previous_status} -> won"
        )
        if marker not in notes:
            notes = (notes + "\n" if notes else "") + marker
        updated = self.local_sweep.update_lead(lead_id, status="won", notes=notes)
        log.info(
            "Lead deposit marked paid",
            extra={"extra_fields": {"lead_id": lead_id, "order_id": order["order_id"]}},
        )
        return {"lead": updated, "revenue_entry": entry, "order": order}

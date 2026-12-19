"""Supply Drop — Product catalog, order & checkout service with pluggable adapters.

Defaults to safe dry-run/sandbox mode. Any live money-moving checkout or payout
creates a pending approval in GovernanceGate and blocks until approved.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx

from ..config import Settings
from ..db import Database, utc_now
from ..governance import GovernanceGate
from ..logging_utils import get_logger

log = get_logger("arme_v2.supply_drop")


class PaymentAdapter:
    name = "dry_run"

    def create_checkout(self, order_id: str, product_name: str, amount_usd: float, currency: str = "usd") -> dict[str, Any]:
        return {
            "provider": self.name,
            "mode": "dry_run",
            "status": "simulated_invoice",
            "checkout_url": f"https://sandbox.arme-v2.local/checkout/{order_id}",
        }


class NowPaymentsAdapter(PaymentAdapter):
    name = "nowpayments"

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key

    def create_checkout(self, order_id: str, product_name: str, amount_usd: float, currency: str = "usd") -> dict[str, Any]:
        if not self.api_key:
            raise RuntimeError("NOWPAYMENTS_API_KEY is not configured")
        resp = httpx.post(
            "https://api.nowpayments.io/v1/invoice",
            headers={"x-api-key": self.api_key, "Content-Type": "application/json"},
            json={
                "price_amount": round(float(amount_usd), 2),
                "price_currency": currency.lower(),
                "order_id": order_id,
                "order_description": product_name,
            },
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
        return {
            "provider": self.name,
            "mode": "live",
            "status": "invoice_created",
            "checkout_url": data.get("invoice_url", ""),
            "external_id": str(data.get("id", "")),
        }


class StripeAdapter(PaymentAdapter):
    name = "stripe"

    def __init__(self, secret_key: str) -> None:
        self.secret_key = secret_key

    def create_checkout(self, order_id: str, product_name: str, amount_usd: float, currency: str = "usd") -> dict[str, Any]:
        if not self.secret_key:
            raise RuntimeError("STRIPE_SECRET_KEY is not configured")
        cents = int(round(float(amount_usd) * 100))
        resp = httpx.post(
            "https://api.stripe.com/v1/checkout/sessions",
            auth=(self.secret_key, ""),
            data={
                "mode": "payment",
                "success_url": f"https://arme-v2.local/success?order_id={order_id}",
                "cancel_url": f"https://arme-v2.local/cancel?order_id={order_id}",
                "line_items[0][price_data][currency]": currency.lower(),
                "line_items[0][price_data][product_data][name]": product_name,
                "line_items[0][price_data][unit_amount]": str(cents),
                "line_items[0][quantity]": "1",
                "client_reference_id": order_id,
            },
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
        return {
            "provider": self.name,
            "mode": "live",
            "status": "checkout_created",
            "checkout_url": data.get("url", ""),
            "external_id": str(data.get("id", "")),
        }


class SupplyDropService:
    def __init__(self, db: Database, settings: Settings, gate: GovernanceGate) -> None:
        self.db = db
        self.settings = settings
        self.gate = gate
        self.gate.register_executor("live_checkout", self._execute_approved_live_checkout)
        self.gate.register_executor("live_payout", self._execute_approved_payout)

    def _get_adapter(self, provider: str, dry_run: bool) -> PaymentAdapter:
        if dry_run or provider == "dry_run":
            return PaymentAdapter()
        if provider == "nowpayments":
            return NowPaymentsAdapter(self.settings.nowpayments_api_key)
        if provider == "stripe":
            return StripeAdapter(self.settings.stripe_secret_key)
        raise ValueError(f"Unsupported payment provider: {provider}")

    def register_product(
        self,
        name: str,
        price_usd: float,
        supplier: str = "",
        category: str = "",
        description: str = "",
        storefront_slug: str | None = None,
        sku: str | None = None,
    ) -> dict[str, Any]:
        sku_val = sku or f"SKU-{uuid.uuid4().hex[:8].upper()}"
        now = utc_now()
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO products (sku, storefront_slug, name, price_usd, supplier, category, description, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sku) DO UPDATE SET
                    storefront_slug=excluded.storefront_slug,
                    name=excluded.name,
                    price_usd=excluded.price_usd,
                    supplier=excluded.supplier,
                    category=excluded.category,
                    description=excluded.description
                """,
                (sku_val, storefront_slug, name, round(float(price_usd), 2), supplier, category, description, now),
            )
        return self.get_product(sku_val)  # type: ignore[return-value]

    def get_product(self, sku: str) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM products WHERE sku = ?", (sku,)).fetchone()
            return dict(row) if row else None

    def list_products(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute("SELECT * FROM products ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def create_order(
        self,
        sku: str,
        provider: str | None = None,
        dry_run: bool = True,
        currency: str = "usd",
    ) -> dict[str, Any]:
        product = self.get_product(sku)
        if not product:
            raise KeyError(f"Product SKU '{sku}' not found")

        chosen_provider = (provider or self.settings.payment_provider or "dry_run").lower()
        if not dry_run:
            # Money-moving live checkout requires explicit human approval.
            approval = self.gate.request_approval(
                action_type="live_checkout",
                module="supply_drop",
                summary=f"Create LIVE {chosen_provider} checkout for {product['name']} (USD {product['price_usd']:.2f})",
                payload={
                    "sku": sku,
                    "product_name": product["name"],
                    "amount_usd": float(product["price_usd"]),
                    "provider": chosen_provider,
                    "currency": currency,
                },
                estimated_cost_usd=0.0,
            )
            return {
                "status": "approval_required",
                "mode": "live",
                "approval": approval,
            }

        return self._persist_order(
            sku=sku,
            product_name=product["name"],
            amount_usd=float(product["price_usd"]),
            provider=chosen_provider,
            currency=currency,
            dry_run=True,
            approval_id=None,
        )

    def request_payout(self, amount_usd: float, destination: str, memo: str = "") -> dict[str, Any]:
        """Any outbound payout is always gated by human approval and daily spend cap."""
        if amount_usd <= 0:
            raise ValueError("Payout amount must be positive")
        approval = self.gate.request_approval(
            action_type="live_payout",
            module="supply_drop",
            summary=f"Outbound payout USD {amount_usd:.2f} to {destination}",
            payload={"amount_usd": round(float(amount_usd), 2), "destination": destination, "memo": memo},
            estimated_cost_usd=round(float(amount_usd), 2),
        )
        return {"status": "approval_required", "approval": approval}

    def _execute_approved_live_checkout(self, payload: dict[str, Any], approval_id: str) -> dict[str, Any]:
        return self._persist_order(
            sku=payload["sku"],
            product_name=payload["product_name"],
            amount_usd=float(payload["amount_usd"]),
            provider=payload["provider"],
            currency=payload.get("currency", "usd"),
            dry_run=False,
            approval_id=approval_id,
        )

    def _execute_approved_payout(self, payload: dict[str, Any], approval_id: str) -> dict[str, Any]:
        payout_id = f"pay_{uuid.uuid4().hex[:10]}"
        log.info(
            "Approved payout recorded",
            extra={"extra_fields": {"payout_id": payout_id, "approval_id": approval_id}},
        )
        return {
            "payout_id": payout_id,
            "status": "approved_recorded",
            "amount_usd": payload["amount_usd"],
            "destination": payload["destination"],
            "memo": payload.get("memo", ""),
        }

    def _persist_order(
        self,
        sku: str,
        product_name: str,
        amount_usd: float,
        provider: str,
        currency: str,
        dry_run: bool,
        approval_id: str | None,
    ) -> dict[str, Any]:
        order_id = f"ord_{uuid.uuid4().hex[:10]}"
        adapter = self._get_adapter(provider, dry_run=dry_run)
        checkout = adapter.create_checkout(order_id, product_name, amount_usd, currency=currency)
        now = utc_now()
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO orders
                    (order_id, sku, product_name, amount_usd, currency, provider, mode, status, checkout_url, approval_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    sku,
                    product_name,
                    round(float(amount_usd), 2),
                    currency.lower(),
                    checkout["provider"],
                    checkout["mode"],
                    checkout["status"],
                    checkout.get("checkout_url", ""),
                    approval_id,
                    now,
                ),
            )
        return self.get_order(order_id)  # type: ignore[return-value]

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            return dict(row) if row else None

    def list_orders(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute("SELECT * FROM orders ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def status(self) -> dict[str, Any]:
        with self.db.session() as conn:
            products = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
            orders = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            rev = conn.execute("SELECT COALESCE(SUM(amount_usd), 0.0) FROM orders").fetchone()[0]
        return {
            "module": "supply_drop",
            "healthy": True,
            "default_provider": self.settings.payment_provider,
            "nowpayments_configured": bool(self.settings.nowpayments_api_key),
            "stripe_configured": bool(self.settings.stripe_secret_key),
            "products_count": int(products),
            "orders_count": int(orders),
            "gross_order_volume_usd": round(float(rev), 2),
        }

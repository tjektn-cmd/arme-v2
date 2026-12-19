"""Supply Drop — Product catalog, order & checkout service with pluggable adapters.

Defaults to safe dry-run/sandbox mode. Any live money-moving checkout or payout
creates a pending approval in GovernanceGate and blocks until approved.

Payment confirmation is webhook-driven: NOWPayments IPN (HMAC-SHA512) and Stripe
(HMAC-SHA256) signatures are verified before an order is marked paid.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from typing import Any

import httpx

from ..config import Settings
from ..db import Database, utc_now
from ..governance import GovernanceGate
from ..logging_utils import get_logger

log = get_logger("arme_v2.supply_drop")

NOWPAYMENTS_PAID_STATUSES = {"finished", "confirmed"}
STRIPE_TOLERANCE_SECONDS = 300


class WebhookSignatureError(ValueError):
    """Raised when a payment webhook signature is missing or invalid."""


def _sorted_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _sorted_json(value[k]) for k in sorted(value)}
    if isinstance(value, list):
        return [_sorted_json(item) for item in value]
    return value


def verify_nowpayments_signature(payload: dict[str, Any], signature: str, secret: str) -> None:
    if not secret:
        raise WebhookSignatureError("NOWPAYMENTS_IPN_SECRET is not configured")
    if not signature:
        raise WebhookSignatureError("Missing NOWPayments IPN signature")
    canonical = json.dumps(_sorted_json(payload), separators=(",", ":"), ensure_ascii=False)
    expected = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha512).hexdigest()
    if not hmac.compare_digest(expected, signature.strip().lower()):
        raise WebhookSignatureError("Invalid NOWPayments IPN signature")


def verify_stripe_signature(
    raw_body: bytes,
    header: str,
    secret: str,
    *,
    tolerance_seconds: int = STRIPE_TOLERANCE_SECONDS,
    now: int | None = None,
) -> None:
    if not secret:
        raise WebhookSignatureError("STRIPE_WEBHOOK_SECRET is not configured")
    if not header:
        raise WebhookSignatureError("Missing Stripe-Signature header")

    timestamp = ""
    signatures: list[str] = []
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            timestamp = value
        elif key == "v1":
            signatures.append(value)
    if not timestamp or not signatures:
        raise WebhookSignatureError("Malformed Stripe-Signature header")
    try:
        ts = int(timestamp)
    except ValueError as exc:
        raise WebhookSignatureError("Malformed Stripe-Signature timestamp") from exc

    current = int(now if now is not None else time.time())
    if abs(current - ts) > tolerance_seconds:
        raise WebhookSignatureError("Stripe webhook timestamp is outside the tolerance window")

    signed = f"{timestamp}.".encode("utf-8") + raw_body
    expected = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, sig) for sig in signatures):
        raise WebhookSignatureError("Invalid Stripe webhook signature")


def sign_nowpayments_payload(payload: dict[str, Any], secret: str) -> str:
    canonical = json.dumps(_sorted_json(payload), separators=(",", ":"), ensure_ascii=False)
    return hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha512).hexdigest()


def sign_stripe_payload(raw_body: bytes, secret: str, timestamp: int | None = None) -> str:
    ts = int(timestamp if timestamp is not None else time.time())
    signed = f"{ts}.".encode("utf-8") + raw_body
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


class PaymentAdapter:
    name = "dry_run"

    def create_checkout(self, order_id: str, product_name: str, amount_usd: float, currency: str = "usd") -> dict[str, Any]:
        return {
            "provider": self.name,
            "mode": "dry_run",
            "status": "simulated_invoice",
            "checkout_url": f"https://sandbox.arme-v2.local/checkout/{order_id}",
            "external_id": "",
        }


class NowPaymentsAdapter(PaymentAdapter):
    name = "nowpayments"

    def __init__(self, api_key: str, public_base_url: str = "") -> None:
        self.api_key = api_key
        self.public_base_url = (public_base_url or "").rstrip("/")

    def create_checkout(self, order_id: str, product_name: str, amount_usd: float, currency: str = "usd") -> dict[str, Any]:
        if not self.api_key:
            raise RuntimeError("NOWPAYMENTS_API_KEY is not configured")
        body: dict[str, Any] = {
            "price_amount": round(float(amount_usd), 2),
            "price_currency": currency.lower(),
            "order_id": order_id,
            "order_description": product_name,
        }
        if self.public_base_url:
            body["ipn_callback_url"] = f"{self.public_base_url}/api/webhooks/nowpayments"
            body["success_url"] = f"{self.public_base_url}/checkout/success?order_id={order_id}"
            body["cancel_url"] = f"{self.public_base_url}/checkout/cancel?order_id={order_id}"
        resp = httpx.post(
            "https://api.nowpayments.io/v1/invoice",
            headers={"x-api-key": self.api_key, "Content-Type": "application/json"},
            json=body,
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

    def __init__(self, secret_key: str, public_base_url: str = "http://127.0.0.1:8080") -> None:
        self.secret_key = secret_key
        self.public_base_url = (public_base_url or "http://127.0.0.1:8080").rstrip("/")

    def create_checkout(self, order_id: str, product_name: str, amount_usd: float, currency: str = "usd") -> dict[str, Any]:
        if not self.secret_key:
            raise RuntimeError("STRIPE_SECRET_KEY is not configured")
        cents = int(round(float(amount_usd) * 100))
        resp = httpx.post(
            "https://api.stripe.com/v1/checkout/sessions",
            auth=(self.secret_key, ""),
            data={
                "mode": "payment",
                "success_url": f"{self.public_base_url}/checkout/success?order_id={order_id}",
                "cancel_url": f"{self.public_base_url}/checkout/cancel?order_id={order_id}",
                "line_items[0][price_data][currency]": currency.lower(),
                "line_items[0][price_data][product_data][name]": product_name,
                "line_items[0][price_data][unit_amount]": str(cents),
                "line_items[0][quantity]": "1",
                "client_reference_id": order_id,
                "metadata[order_id]": order_id,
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
        self._paid_hooks: list[Any] = []

    def add_paid_hook(self, fn: Any) -> None:
        self._paid_hooks.append(fn)

    def _get_adapter(self, provider: str, dry_run: bool) -> PaymentAdapter:
        if dry_run or provider == "dry_run":
            return PaymentAdapter()
        if provider == "nowpayments":
            return NowPaymentsAdapter(self.settings.nowpayments_api_key, self.settings.public_base_url)
        if provider == "stripe":
            return StripeAdapter(self.settings.stripe_secret_key, self.settings.public_base_url)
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
        external_url: str = "",
    ) -> dict[str, Any]:
        sku_val = sku or f"SKU-{uuid.uuid4().hex[:8].upper()}"
        now = utc_now()
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO products (sku, storefront_slug, name, price_usd, supplier, category, description, external_url, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sku) DO UPDATE SET
                    storefront_slug=excluded.storefront_slug,
                    name=excluded.name,
                    price_usd=excluded.price_usd,
                    supplier=excluded.supplier,
                    category=excluded.category,
                    description=excluded.description,
                    external_url=excluded.external_url
                """,
                (
                    sku_val,
                    storefront_slug,
                    name,
                    round(float(price_usd), 2),
                    supplier,
                    category,
                    description,
                    external_url or "",
                    now,
                ),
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
        storefront_slug: str = "",
        lead_id: int | None = None,
        order_kind: str = "product",
    ) -> dict[str, Any]:
        product = self.get_product(sku)
        if not product:
            raise KeyError(f"Product SKU '{sku}' not found")

        chosen_provider = (provider or self.settings.payment_provider or "dry_run").lower()
        kind = (order_kind or "product").strip().lower() or "product"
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
                    "storefront_slug": storefront_slug or (product.get("storefront_slug") or ""),
                    "lead_id": int(lead_id) if lead_id is not None else None,
                    "order_kind": kind,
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
            storefront_slug=storefront_slug or (product.get("storefront_slug") or ""),
            lead_id=lead_id,
            order_kind=kind,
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
            storefront_slug=str(payload.get("storefront_slug") or ""),
            lead_id=payload.get("lead_id"),
            order_kind=str(payload.get("order_kind") or "product"),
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
        storefront_slug: str = "",
        lead_id: int | None = None,
        order_kind: str = "product",
    ) -> dict[str, Any]:
        order_id = f"ord_{uuid.uuid4().hex[:10]}"
        adapter = self._get_adapter(provider, dry_run=dry_run)
        checkout = adapter.create_checkout(order_id, product_name, amount_usd, currency=currency)
        now = utc_now()
        lead_val = int(lead_id) if lead_id not in (None, "") else None
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO orders
                    (order_id, sku, product_name, amount_usd, currency, provider, mode, status,
                     checkout_url, approval_id, external_id, storefront_slug, paid_at, lead_id,
                     order_kind, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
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
                    checkout.get("external_id", ""),
                    storefront_slug,
                    lead_val,
                    (order_kind or "product").strip().lower() or "product",
                    now,
                ),
            )
        return self.get_order(order_id)  # type: ignore[return-value]

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            return dict(row) if row else None

    def find_order_for_payment(
        self,
        *,
        order_id: str = "",
        external_id: str = "",
    ) -> dict[str, Any] | None:
        with self.db.session() as conn:
            if order_id:
                row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
                if row:
                    return dict(row)
            if external_id:
                row = conn.execute(
                    "SELECT * FROM orders WHERE external_id = ? AND external_id != ''",
                    (external_id,),
                ).fetchone()
                if row:
                    return dict(row)
        return None

    def list_orders(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute("SELECT * FROM orders ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def list_lead_orders(self, lead_id: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            if lead_id is None:
                rows = conn.execute(
                    """
                    SELECT * FROM orders
                    WHERE lead_id IS NOT NULL AND order_kind IN ('deposit', 'service')
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM orders
                    WHERE lead_id = ? AND order_kind IN ('deposit', 'service')
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (int(lead_id), limit),
                ).fetchall()
            return [dict(r) for r in rows]

    def _record_payment_event(self, provider: str, event_id: str, order_id: str, payload: dict[str, Any]) -> bool:
        """Insert a webhook event. Returns False when this event was already processed."""
        with self.db.session() as conn:
            existing = conn.execute(
                "SELECT id FROM payment_events WHERE provider = ? AND event_id = ?",
                (provider, event_id),
            ).fetchone()
            if existing:
                return False
            conn.execute(
                """
                INSERT INTO payment_events (provider, event_id, order_id, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (provider, event_id, order_id, json.dumps(payload, default=str), utc_now()),
            )
        return True

    def mark_order_paid(self, order_id: str, *, provider: str, event_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        order = self.get_order(order_id)
        if not order:
            raise KeyError(f"Order '{order_id}' not found")
        if order["mode"] == "dry_run":
            raise ValueError("Dry-run orders cannot be marked paid by a payment webhook")

        inserted = self._record_payment_event(provider, event_id, order_id, payload)
        if order["status"] == "paid":
            return {"order": order, "already_paid": True, "duplicate_event": not inserted}

        if not inserted:
            refreshed = self.get_order(order_id)
            return {"order": refreshed, "already_paid": refreshed["status"] == "paid" if refreshed else False, "duplicate_event": True}

        now = utc_now()
        with self.db.session() as conn:
            conn.execute(
                "UPDATE orders SET status = 'paid', paid_at = ? WHERE order_id = ? AND status != 'paid'",
                (now, order_id),
            )
        paid = self.get_order(order_id)
        log.info(
            "Order marked paid",
            extra={"extra_fields": {"order_id": order_id, "provider": provider, "event_id": event_id}},
        )
        for hook in self._paid_hooks:
            try:
                hook(paid or {})
            except Exception as exc:
                log.warning("Paid-order hook failed", extra={"extra_fields": {"error": str(exc)}})
        return {"order": paid, "already_paid": False, "duplicate_event": False}

    def handle_nowpayments_ipn(self, payload: dict[str, Any], signature: str) -> dict[str, Any]:
        verify_nowpayments_signature(payload, signature, self.settings.nowpayments_ipn_secret)
        payment_status = str(payload.get("payment_status") or payload.get("invoice_status") or "").lower()
        order_id = str(payload.get("order_id") or "")
        external_id = str(payload.get("invoice_id") or payload.get("id") or payload.get("payment_id") or "")
        event_id = str(payload.get("payment_id") or payload.get("invoice_id") or payload.get("id") or "")
        if not event_id:
            event_id = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        event_id = f"{event_id}:{payment_status or 'unknown'}"

        order = self.find_order_for_payment(order_id=order_id, external_id=external_id)
        if not order:
            raise KeyError("No matching order for NOWPayments IPN")
        if payment_status not in NOWPAYMENTS_PAID_STATUSES:
            self._record_payment_event("nowpayments", event_id, order["order_id"], payload)
            return {"ok": True, "ignored": True, "payment_status": payment_status, "order_id": order["order_id"]}
        result = self.mark_order_paid(order["order_id"], provider="nowpayments", event_id=event_id, payload=payload)
        return {"ok": True, "ignored": False, **result}

    def handle_stripe_webhook(self, raw_body: bytes, signature_header: str) -> dict[str, Any]:
        verify_stripe_signature(raw_body, signature_header, self.settings.stripe_webhook_secret)
        try:
            event = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Stripe webhook body is not valid JSON") from exc

        event_id = str(event.get("id") or "")
        event_type = str(event.get("type") or "")
        if not event_id:
            raise ValueError("Stripe webhook is missing event id")

        data_object = (event.get("data") or {}).get("object") or {}
        order_id = str(
            data_object.get("client_reference_id")
            or (data_object.get("metadata") or {}).get("order_id")
            or ""
        )
        external_id = str(data_object.get("id") or "")
        order = self.find_order_for_payment(order_id=order_id, external_id=external_id)

        if event_type != "checkout.session.completed":
            if order:
                self._record_payment_event("stripe", event_id, order["order_id"], event)
            return {"ok": True, "ignored": True, "event_type": event_type}

        payment_status = str(data_object.get("payment_status") or "").lower()
        if payment_status and payment_status != "paid":
            if order:
                self._record_payment_event("stripe", event_id, order["order_id"], event)
            return {"ok": True, "ignored": True, "payment_status": payment_status}

        if not order:
            raise KeyError("No matching order for Stripe webhook")
        result = self.mark_order_paid(order["order_id"], provider="stripe", event_id=event_id, payload=event)
        return {"ok": True, "ignored": False, **result}

    def revenue_summary(self) -> dict[str, Any]:
        with self.db.session() as conn:
            gross = conn.execute("SELECT COALESCE(SUM(amount_usd), 0.0) FROM orders").fetchone()[0]
            dry_run = conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0.0) FROM orders WHERE mode = 'dry_run'"
            ).fetchone()[0]
            live = conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0.0) FROM orders WHERE mode = 'live'"
            ).fetchone()[0]
            paid = conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0.0) FROM orders WHERE status = 'paid' AND mode = 'live'"
            ).fetchone()[0]
            paid_count = conn.execute(
                "SELECT COUNT(*) FROM orders WHERE status = 'paid' AND mode = 'live'"
            ).fetchone()[0]
        return {
            "gross_order_volume_usd": round(float(gross), 2),
            "dry_run_order_volume_usd": round(float(dry_run), 2),
            "live_order_volume_usd": round(float(live), 2),
            "paid_revenue_usd": round(float(paid), 2),
            "paid_orders_count": int(paid_count),
        }

    def status(self) -> dict[str, Any]:
        with self.db.session() as conn:
            products = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
            orders = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        revenue = self.revenue_summary()
        return {
            "module": "supply_drop",
            "healthy": True,
            "default_provider": self.settings.payment_provider,
            "nowpayments_configured": bool(self.settings.nowpayments_api_key),
            "stripe_configured": bool(self.settings.stripe_secret_key),
            "products_count": int(products),
            "orders_count": int(orders),
            **revenue,
        }

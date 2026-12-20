"""Zero-inventory Dropship Product & Margin Scout for ARME v2.

Flow: sell first on a storefront (Shopify, WooCommerce, ...), then fulfil each
order through a supplier (CJdropshipping, Zendrop, Spocket, Printful, US
wholesalers, ...). No inventory is bought up front.

Two pieces:
- score_product(): a deterministic, transparent margin & viability engine. Every
  number is derived from the inputs with the formulas below; nothing is estimated
  from outside data.
- generate_product_assets(): honest storefront copy + short-form ad hooks. Uses the
  existing provider-agnostic LLM adapter when configured (daily spend cap checked
  before the call, spend logged in the Governance ledger, exactly like the Crew
  Strategist) and a clean template otherwise. Output never includes testimonials,
  reviews, sales counts, popularity or supplier claims; the shipping note is always
  computed from shipping_days.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

from ..db import Database, utc_now
from ..logging_utils import get_logger

log = get_logger("arme_v2.dropship")

STATUSES = ("scouted", "approved", "listed", "paused", "rejected")

DEFAULTS: dict[str, float] = {
    "unit_cost_usd": 0.0,
    "shipping_cost_usd": 0.0,
    "payment_fee_pct": 2.9,
    "payment_fee_fixed_usd": 0.30,
    "ad_cpa_usd": 12.0,
    "return_rate_pct": 5.0,
    "shipping_days": 7,
}

# Verdict thresholds.
MIN_MARGIN_PCT = 15.0
WINNER_MARGIN_PCT = 25.0
WINNER_MIN_PROFIT_USD = 12.0
WINNER_MAX_SHIPPING_DAYS = 12
MAX_SHIPPING_DAYS = 15

SCORE_FIELDS = (
    "unit_cost_usd",
    "shipping_cost_usd",
    "sale_price_usd",
    "payment_fee_pct",
    "payment_fee_fixed_usd",
    "ad_cpa_usd",
    "return_rate_pct",
    "shipping_days",
)

LIMITS: dict[str, tuple[float, float]] = {
    "unit_cost_usd": (0.0, 100_000.0),
    "shipping_cost_usd": (0.0, 100_000.0),
    "sale_price_usd": (0.01, 100_000.0),
    "payment_fee_pct": (0.0, 50.0),
    "payment_fee_fixed_usd": (0.0, 100.0),
    "ad_cpa_usd": (0.0, 100_000.0),
    "return_rate_pct": (0.0, 100.0),
    "shipping_days": (0, 365),
}


class DropshipError(ValueError):
    """Invalid input (maps to HTTP 422)."""

    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))
        self.errors = errors


# ------------------------------------------------------------------ helpers
def _num(value: Any, name: str, errors: dict[str, str], integer: bool = False) -> float | int | None:
    if isinstance(value, bool) or value is None:
        errors[name] = "must be a number"
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        errors[name] = "must be a number"
        return None
    if not math.isfinite(f):
        errors[name] = "must be a finite number"
        return None
    lo, hi = LIMITS[name]
    if f < lo or f > hi:
        errors[name] = f"must be between {lo:g} and {hi:g}"
        return None
    if integer:
        if f != int(f):
            errors[name] = "must be a whole number of days"
            return None
        return int(f)
    return f


def normalize_inputs(data: dict[str, Any], partial: bool = False) -> dict[str, Any]:
    """Validate numeric scoring inputs. With partial=True only provided keys are returned."""
    errors: dict[str, str] = {}
    out: dict[str, Any] = {}
    for name in SCORE_FIELDS:
        if name in data and data[name] is not None:
            v = _num(data[name], name, errors, integer=(name == "shipping_days"))
            if v is not None:
                out[name] = v
        elif not partial:
            if name == "sale_price_usd":
                errors[name] = "is required"
            else:
                out[name] = DEFAULTS[name]
    if errors:
        raise DropshipError(errors)
    return out


def _clean_text(value: Any, name: str, max_len: int, required: bool, errors: dict[str, str]) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        errors[name] = "must be text"
        return ""
    v = re.sub(r"\s+", " ", value).strip()
    if required and not v:
        errors[name] = "is required"
    if len(v) > max_len:
        errors[name] = f"must be at most {max_len} characters"
    return v


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:80] or "product"


def _money(x: float) -> str:
    return ("-$" if x < 0 else "$") + f"{abs(x):,.2f}"


# --------------------------------------------------------------- scoring
def score_product(data: dict[str, Any]) -> dict[str, Any]:
    """Deterministic margin & viability calculation. Raises DropshipError on bad input."""
    inp = normalize_inputs(data, partial=False)
    unit_cost = float(inp["unit_cost_usd"])
    shipping_cost = float(inp["shipping_cost_usd"])
    sale_price = float(inp["sale_price_usd"])
    fee_pct = float(inp["payment_fee_pct"])
    fee_fixed = float(inp["payment_fee_fixed_usd"])
    ad_cpa = float(inp["ad_cpa_usd"])
    return_pct = float(inp["return_rate_pct"])
    shipping_days = int(inp["shipping_days"])

    landed_cost = unit_cost + shipping_cost
    payment_fee = sale_price * (fee_pct / 100.0) + fee_fixed
    return_buffer = sale_price * (return_pct / 100.0)
    gross_before_ads = sale_price - landed_cost - payment_fee - return_buffer
    net_profit = gross_before_ads - ad_cpa
    net_margin_pct = (net_profit / sale_price) * 100.0 if sale_price > 0 else 0.0
    breakeven_roas = round(sale_price / gross_before_ads, 2) if gross_before_ads > 0 else None

    # Round for storage and stable threshold comparisons (avoid float noise).
    landed_cost_r = round(landed_cost, 2)
    payment_fee_r = round(payment_fee, 2)
    return_buffer_r = round(return_buffer, 2)
    gross_r = round(gross_before_ads, 2)
    net_profit_r = round(net_profit, 2)
    margin_r = round(net_margin_pct, 2)

    reasons: list[str] = []
    if gross_r <= 0:
        reasons.append(
            f"Nothing left before ads: sale price {_money(sale_price)} does not cover landed cost, "
            f"payment fees and the return buffer (gross before ads {_money(gross_r)})."
        )
    if net_profit_r <= 0:
        reasons.append(
            f"Loses money per order after the {_money(ad_cpa)} ad cost (net profit {_money(net_profit_r)})."
        )
    if margin_r < MIN_MARGIN_PCT:
        reasons.append(f"Net margin {margin_r:.1f}% is below the {MIN_MARGIN_PCT:.0f}% minimum.")
    if shipping_days > MAX_SHIPPING_DAYS:
        reasons.append(
            f"Estimated shipping of {shipping_days} days is over {MAX_SHIPPING_DAYS} days, which drives "
            "refunds, chargebacks and complaints."
        )

    if reasons:
        verdict = "reject"
    elif (
        margin_r >= WINNER_MARGIN_PCT
        and net_profit_r >= WINNER_MIN_PROFIT_USD
        and shipping_days <= WINNER_MAX_SHIPPING_DAYS
    ):
        verdict = "winner"
        reasons.append(
            f"Net margin {margin_r:.1f}% (>= {WINNER_MARGIN_PCT:.0f}%), net profit {_money(net_profit_r)} per order "
            f"(>= {_money(WINNER_MIN_PROFIT_USD)}), shipping {shipping_days} days (<= {WINNER_MAX_SHIPPING_DAYS})."
        )
    else:
        verdict = "borderline"
        if margin_r < WINNER_MARGIN_PCT:
            reasons.append(
                f"Net margin {margin_r:.1f}% is between {MIN_MARGIN_PCT:.0f}% and {WINNER_MARGIN_PCT:.0f}%: workable but thin."
            )
        if net_profit_r < WINNER_MIN_PROFIT_USD:
            reasons.append(
                f"Thin profit per order: {_money(net_profit_r)} is below the {_money(WINNER_MIN_PROFIT_USD)} winner threshold."
            )
        if shipping_days > WINNER_MAX_SHIPPING_DAYS:
            reasons.append(
                f"Shipping of {shipping_days} days is slower than the {WINNER_MAX_SHIPPING_DAYS}-day winner limit "
                f"(still within {MAX_SHIPPING_DAYS} days)."
            )

    return {
        "inputs": {
            "unit_cost_usd": unit_cost,
            "shipping_cost_usd": shipping_cost,
            "sale_price_usd": sale_price,
            "payment_fee_pct": fee_pct,
            "payment_fee_fixed_usd": fee_fixed,
            "ad_cpa_usd": ad_cpa,
            "return_rate_pct": return_pct,
            "shipping_days": shipping_days,
        },
        "landed_cost_usd": landed_cost_r,
        "payment_fee_usd": payment_fee_r,
        "return_buffer_usd": return_buffer_r,
        "gross_before_ads_usd": gross_r,
        "net_profit_usd": net_profit_r,
        "net_margin_pct": margin_r,
        "breakeven_roas": breakeven_roas,
        "verdict": verdict,
        "verdict_reasons": reasons,
        "formulas": {
            "landed_cost_usd": "unit_cost + shipping_cost",
            "payment_fee_usd": "sale_price * payment_fee_pct / 100 + payment_fee_fixed",
            "return_buffer_usd": "sale_price * return_rate_pct / 100",
            "gross_before_ads_usd": "sale_price - landed_cost - payment_fee - return_buffer",
            "net_profit_usd": "gross_before_ads - ad_cpa",
            "net_margin_pct": "net_profit / sale_price * 100",
            "breakeven_roas": "sale_price / gross_before_ads (null if gross_before_ads <= 0)",
        },
        "thresholds": {
            "reject_if": "net_profit <= 0 OR net_margin_pct < 15 OR shipping_days > 15 OR gross_before_ads <= 0",
            "winner_if": "net_margin_pct >= 25 AND net_profit >= 12 AND shipping_days <= 12",
            "borderline": "everything else",
        },
    }


# ---------------------------------------------------------- copy generation
def shipping_note(shipping_days: int) -> str:
    d = int(shipping_days)
    if d <= 0:
        return "Delivery time depends on your location and is confirmed at checkout."
    lo = max(1, d - 2) if d > 3 else d
    hi = d + 3
    return (
        f"Estimated delivery: about {lo}-{hi} days after your order is placed "
        f"(supplier estimate of {d} days, plus processing). Delivery can take longer depending on "
        "your location and carrier delays."
    )


def _days_of(product: dict[str, Any]) -> int:
    v = product.get("shipping_days")
    return int(v) if v is not None else int(DEFAULTS["shipping_days"])


def template_assets(product: dict[str, Any]) -> dict[str, Any]:
    title = product["title"]
    niche = (product.get("niche") or "").strip()
    days = _days_of(product)
    for_niche = f" for {niche}" if niche else ""
    note = shipping_note(days)
    copy = {
        "headline": title,
        "subheadline": f"A practical pick{for_niche}. Check the details below and the delivery estimate before you order.",
        "bullets": [
            f"{title}: see the product photos and description for exact size, materials and what's included.",
            "Ordered online and shipped directly to your address.",
            "Compare the specifications with what you need before buying.",
            "Questions before or after ordering? Contact us and we'll help.",
            "The delivery estimate is shown below so you know what to expect.",
        ],
        "shipping_note": note,
        "faq": [
            {"question": "How long does shipping take?", "answer": note},
            {
                "question": "Where does my order ship from?",
                "answer": "Orders are fulfilled by our supply partner and shipped directly to you. You'll receive tracking details once your order ships.",
            },
            {
                "question": "What if something is wrong with my order?",
                "answer": "Contact us with your order number and photos of the issue, and we'll work with you on a replacement or refund according to our return policy.",
            },
        ],
    }
    hooks = [
        {
            "hook": f"Looking for {title.lower()}{for_niche}? Here's a quick look.",
            "angle": "product demo",
            "cta": "Tap to see the details and delivery estimate.",
        },
        {
            "hook": f"Three things to check before you buy {title.lower()}.",
            "angle": "buyer education",
            "cta": "See the full specs on the product page.",
        },
        {
            "hook": f"Unboxing {title.lower()}: what's actually in the box.",
            "angle": "unboxing",
            "cta": "Link in bio for details.",
        },
    ]
    return {"product_copy": copy, "ad_hooks": hooks}


COPY_SYSTEM_PROMPT = (
    "You write honest ecommerce product copy and short-form video ad hooks for a small online store. "
    "You only use facts given to you. You never invent testimonials, reviews, ratings, customer counts, "
    "sales numbers, popularity claims ('best seller', 'viral', 'trending'), awards, guarantees, medical or "
    "health claims, discounts, scarcity or urgency ('only 3 left', 'today only'), or claims about the "
    "supplier. You never promise delivery times other than the estimate provided. Return ONLY a JSON object."
)

_BANNED_PATTERNS = [
    r"testimonial", r"\breviews?\b", r"\brated\b", r"\bstars?\b", r"\bcustomers? (say|love)",
    r"best[ -]?sell", r"\bviral\b", r"trending", r"#1\b", r"number one", r"\bguarantee",
    r"as seen on", r"\bcures?\b", r"clinically", r"doctor[- ]recommended", r"\bmiracle\b",
    r"only \d+ left", r"today only", r"limited time", r"sold out", r"\d[\d,.]*\+? (sold|happy customers|orders)",
    r"\baward", r"\bfree shipping\b",
]
_BANNED_RE = re.compile("|".join(_BANNED_PATTERNS), re.IGNORECASE)


def build_copy_prompt(product: dict[str, Any]) -> str:
    days = _days_of(product)
    payload = {
        "title": product["title"],
        "niche": product.get("niche") or "",
        "sale_price_usd": product.get("sale_price_usd"),
        "estimated_shipping_days": days,
        "shipping_note_to_use": shipping_note(days),
    }
    schema = {
        "product_copy": {
            "headline": "string",
            "subheadline": "string",
            "bullets": ["5 strings"],
            "shipping_note": "string (use shipping_note_to_use)",
            "faq": [{"question": "string", "answer": "string"}, "... 3 total"],
        },
        "ad_hooks": [{"hook": "string", "angle": "string", "cta": "string"}, "... 3 total"],
    }
    return (
        "Write storefront copy and 3 TikTok/Reels ad hooks for this product.\n\nDATA:\n"
        + json.dumps(payload, indent=2)
        + "\n\nRULES:\n"
        "1. Use only the data above. Do not invent materials, dimensions, features, certifications or brand claims.\n"
        "2. No testimonials, reviews, ratings, sales counts, popularity, guarantees, health claims, discounts, "
        "scarcity or urgency.\n"
        "3. shipping_note must be exactly shipping_note_to_use.\n"
        "4. bullets: exactly 5 concrete, honest benefit/feature bullets. faq: exactly 3 Q&As. ad_hooks: exactly 3.\n"
        "5. Return ONLY JSON matching this shape:\n"
        + json.dumps(schema, indent=2)
    )


def _strip_json_fences(text: str) -> str:
    t = (text or "").strip()
    m = re.match(r"^\x60\x60\x60[a-zA-Z0-9_-]*\s*\n?([\s\S]*?)\n?\x60\x60\x60$", t)
    if m:
        t = m.group(1).strip()
    start, end = t.find("{"), t.rfind("}")
    if start >= 0 and end > start:
        t = t[start : end + 1]
    return t


def _s(v: Any, max_len: int = 400) -> str | None:
    if not isinstance(v, str):
        return None
    v = re.sub(r"<[^>]*>", "", v)
    v = re.sub(r"\s+", " ", v).strip()
    if not v or len(v) > max_len:
        return None
    return v


def validate_assets(raw: Any, product: dict[str, Any]) -> dict[str, Any] | None:
    """Strictly validate LLM output. Returns cleaned assets or None (caller falls back)."""
    if not isinstance(raw, dict):
        return None
    pc = raw.get("product_copy")
    hooks = raw.get("ad_hooks")
    if not isinstance(pc, dict) or not isinstance(hooks, list):
        return None
    headline = _s(pc.get("headline"), 200)
    subheadline = _s(pc.get("subheadline"), 400)
    bullets_in = pc.get("bullets")
    faq_in = pc.get("faq")
    if not headline or not subheadline or not isinstance(bullets_in, list) or not isinstance(faq_in, list):
        return None
    bullets = [_s(b, 300) for b in bullets_in]
    if len(bullets) != 5 or any(b is None for b in bullets):
        return None
    faq = []
    for item in faq_in:
        if not isinstance(item, dict):
            return None
        q = _s(item.get("question") or item.get("q"), 200)
        a = _s(item.get("answer") or item.get("a"), 600)
        if not q or not a:
            return None
        faq.append({"question": q, "answer": a})
    if len(faq) != 3:
        return None
    clean_hooks = []
    for h in hooks:
        if not isinstance(h, dict):
            return None
        hook, angle, cta = _s(h.get("hook"), 300), _s(h.get("angle"), 120), _s(h.get("cta"), 200)
        if not hook or not angle or not cta:
            return None
        clean_hooks.append({"hook": hook, "angle": angle, "cta": cta})
    if len(clean_hooks) != 3:
        return None

    days = _days_of(product)
    assets = {
        "product_copy": {
            "headline": headline,
            "subheadline": subheadline,
            "bullets": bullets,
            # Always the deterministic, honest estimate; never trust model-written delivery promises.
            "shipping_note": shipping_note(days),
            "faq": faq,
        },
        "ad_hooks": clean_hooks,
    }
    check = {
        "headline": headline,
        "subheadline": subheadline,
        "bullets": bullets,
        "faq": faq,
        "hooks": clean_hooks,
    }
    if _BANNED_RE.search(json.dumps(check)):
        log.warning("LLM dropship copy contained disallowed claims; falling back to template")
        return None
    return assets


def generate_product_assets(product: dict[str, Any], llm: Any | None) -> tuple[dict[str, Any], str]:
    """Return (assets, mode). mode is 'llm', 'template', or 'llm_fallback_template'."""
    if llm is None or not getattr(llm, "configured", False):
        return template_assets(product), "template"
    text = llm.complete_text(
        COPY_SYSTEM_PROMPT,
        build_copy_prompt(product),
        purpose=f"dropship_copy:{product.get('slug', '')}",
    )
    if text:
        try:
            parsed = json.loads(_strip_json_fences(text))
        except (ValueError, TypeError):
            parsed = None
        assets = validate_assets(parsed, product)
        if assets is not None:
            return assets, "llm"
    return template_assets(product), "llm_fallback_template"


# ------------------------------------------------------------------ service
_COMPUTED = (
    "landed_cost_usd",
    "payment_fee_usd",
    "return_buffer_usd",
    "net_profit_usd",
    "net_margin_pct",
    "breakeven_roas",
    "verdict",
)


class DropshipService:
    def __init__(self, db: Database, llm: Any | None = None) -> None:
        self.db = db
        self.llm = llm

    # ------------------------------------------------------------- rows
    @staticmethod
    def _row_to_dict(row: Any) -> dict[str, Any]:
        d = dict(row)
        d["verdict_reasons"] = json.loads(d.pop("verdict_reasons_json") or "[]")
        pc = d.pop("product_copy_json", None)
        ah = d.pop("ad_hooks_json", None)
        d["product_copy"] = json.loads(pc) if pc else None
        d["ad_hooks"] = json.loads(ah) if ah else None
        d["gross_before_ads_usd"] = score_product({k: d[k] for k in SCORE_FIELDS})["gross_before_ads_usd"]
        return d

    def _unique_slug(self, conn: Any, base: str) -> str:
        slug, n = base, 2
        while conn.execute("SELECT 1 FROM dropship_products WHERE slug = ?", (slug,)).fetchone():
            slug = f"{base}-{n}"
            n += 1
        return slug

    # ------------------------------------------------------------- CRUD
    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        errors: dict[str, str] = {}
        title = _clean_text(data.get("title"), "title", 200, True, errors)
        niche = _clean_text(data.get("niche"), "niche", 120, False, errors)
        platform = _clean_text(data.get("supplier_platform"), "supplier_platform", 80, False, errors)
        supplier_url = _clean_text(data.get("supplier_url"), "supplier_url", 500, False, errors)
        notes = _clean_text(data.get("notes"), "notes", 2000, False, errors)
        if supplier_url and not re.match(r"^https?://", supplier_url, re.IGNORECASE):
            errors["supplier_url"] = "must start with http:// or https://"
        slug_in = _clean_text(data.get("slug"), "slug", 80, False, errors)
        status = data.get("status") or "scouted"
        if status not in STATUSES:
            errors["status"] = f"must be one of {', '.join(STATUSES)}"
        if errors:
            raise DropshipError(errors)
        score = score_product(data)
        inp = score["inputs"]
        now = utc_now()
        with self.db.session() as conn:
            if slug_in:
                slug = slugify(slug_in)
                if conn.execute("SELECT 1 FROM dropship_products WHERE slug = ?", (slug,)).fetchone():
                    raise DropshipError({"slug": "already exists"})
            else:
                slug = self._unique_slug(conn, slugify(title))
            cur = conn.execute(
                """INSERT INTO dropship_products (
                    slug, title, niche, supplier_platform, supplier_url,
                    unit_cost_usd, shipping_cost_usd, sale_price_usd, payment_fee_pct,
                    payment_fee_fixed_usd, ad_cpa_usd, return_rate_pct, shipping_days,
                    landed_cost_usd, payment_fee_usd, return_buffer_usd, net_profit_usd,
                    net_margin_pct, breakeven_roas, verdict, verdict_reasons_json,
                    status, notes, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    slug, title, niche, platform, supplier_url,
                    inp["unit_cost_usd"], inp["shipping_cost_usd"], inp["sale_price_usd"], inp["payment_fee_pct"],
                    inp["payment_fee_fixed_usd"], inp["ad_cpa_usd"], inp["return_rate_pct"], inp["shipping_days"],
                    score["landed_cost_usd"], score["payment_fee_usd"], score["return_buffer_usd"],
                    score["net_profit_usd"], score["net_margin_pct"], score["breakeven_roas"], score["verdict"],
                    json.dumps(score["verdict_reasons"]), status, notes, now, now,
                ),
            )
            pid = int(cur.lastrowid)
        log.info("Dropship product scouted", extra={"extra_fields": {"id": pid, "slug": slug, "verdict": score["verdict"]}})
        result = self.get(pid)
        assert result is not None
        return result

    def get(self, product_id: int) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM dropship_products WHERE id = ?", (product_id,)).fetchone()
        return self._row_to_dict(row) if row else None

    def list(self, limit: int = 500) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM dropship_products ORDER BY id DESC LIMIT ?", (max(1, min(int(limit), 2000)),)
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def summary(self) -> dict[str, int]:
        with self.db.session() as conn:
            row = conn.execute(
                """SELECT COUNT(*) AS total,
                          SUM(CASE WHEN verdict = 'winner' THEN 1 ELSE 0 END) AS winners,
                          SUM(CASE WHEN verdict = 'borderline' THEN 1 ELSE 0 END) AS borderline,
                          SUM(CASE WHEN verdict = 'reject' THEN 1 ELSE 0 END) AS rejected,
                          SUM(CASE WHEN status = 'listed' THEN 1 ELSE 0 END) AS listed
                   FROM dropship_products"""
            ).fetchone()
        return {k: int(row[k] or 0) for k in ("total", "winners", "borderline", "rejected", "listed")}

    def status(self) -> dict[str, Any]:
        s = self.summary()
        return {
            "products_total": s["total"],
            "winners": s["winners"],
            "borderline": s["borderline"],
            "rejected": s["rejected"],
            "listed": s["listed"],
            "llm_configured": bool(self.llm is not None and getattr(self.llm, "configured", False)),
        }

    def update(self, product_id: int, changes: dict[str, Any]) -> dict[str, Any]:
        current = self.get(product_id)
        if current is None:
            raise KeyError(f"Dropship product {product_id} not found")
        errors: dict[str, str] = {}
        updates: dict[str, Any] = {}
        for name, max_len in (("title", 200), ("niche", 120), ("supplier_platform", 80), ("supplier_url", 500), ("notes", 2000)):
            if name in changes and changes[name] is not None:
                updates[name] = _clean_text(changes[name], name, max_len, name == "title", errors)
        if updates.get("supplier_url") and not re.match(r"^https?://", updates["supplier_url"], re.IGNORECASE):
            errors["supplier_url"] = "must start with http:// or https://"
        if changes.get("status") is not None:
            if changes["status"] not in STATUSES:
                errors["status"] = f"must be one of {', '.join(STATUSES)}"
            else:
                updates["status"] = changes["status"]
        if errors:
            raise DropshipError(errors)
        numeric = normalize_inputs({k: v for k, v in changes.items() if k in SCORE_FIELDS}, partial=True)
        rescore = any(float(numeric[k]) != float(current[k]) for k in numeric)
        updates.update(numeric)
        if rescore:
            merged = {k: numeric.get(k, current[k]) for k in SCORE_FIELDS}
            score = score_product(merged)
            for k in _COMPUTED:
                updates[k] = score[k]
            updates["verdict_reasons_json"] = json.dumps(score["verdict_reasons"])
        if updates:
            updates["updated_at"] = utc_now()
            cols = ", ".join(f"{k} = ?" for k in updates)
            with self.db.session() as conn:
                conn.execute(f"UPDATE dropship_products SET {cols} WHERE id = ?", (*updates.values(), product_id))
        result = self.get(product_id)
        assert result is not None
        return result

    def generate_copy(self, product_id: int) -> tuple[dict[str, Any], str]:
        product = self.get(product_id)
        if product is None:
            raise KeyError(f"Dropship product {product_id} not found")
        assets, mode = generate_product_assets(product, self.llm)
        with self.db.session() as conn:
            conn.execute(
                "UPDATE dropship_products SET product_copy_json = ?, ad_hooks_json = ?, "
                "copy_generation_mode = ?, updated_at = ? WHERE id = ?",
                (json.dumps(assets["product_copy"]), json.dumps(assets["ad_hooks"]), mode, utc_now(), product_id),
            )
        log.info("Dropship copy generated", extra={"extra_fields": {"id": product_id, "mode": mode}})
        result = self.get(product_id)
        assert result is not None
        return result, mode

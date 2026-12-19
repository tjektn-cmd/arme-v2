"""Niche Builder — Generates clean static storefronts & product catalogs.

Upgraded from OG ARME's claude-niche_builder.py and claude-ebay_store.py:
- Clean HTML escaping (prevents XSS from product data)
- Writes both index.html and catalog.json into data/storefronts/<slug>/
- Registers every product in Supply Drop automatically
- Storefronts start as 'draft'; publishing publicly requires GovernanceGate approval
- Draft HTML is private: operators need a Bearer token or a preview token
- Order buttons POST to a public checkout route that only accepts published storefronts
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import secrets
from pathlib import Path
from typing import Any

from ..config import Settings
from ..db import Database, utc_now
from ..governance import GovernanceGate
from ..logging_utils import get_logger
from .supply_drop import SupplyDropService

log = get_logger("arme_v2.niche_builder")

STORE_CSS = """
:root {
  --bg: #0b1120; --surface: #131c31; --card: #19243d; --text: #f1f5f9;
  --muted: #94a3b8; --accent: #38bdf8; --accent-strong: #0284c7; --border: #263554;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--bg); color: var(--text); line-height: 1.6; padding-bottom: 4rem; }
header { background: rgba(11, 17, 32, 0.92); backdrop-filter: blur(8px);
  border-bottom: 1px solid var(--border); padding: 1.25rem 2rem; position: sticky;
  top: 0; display: flex; justify-content: space-between; align-items: center; }
.brand { font-size: 1.25rem; font-weight: 700; letter-spacing: -0.02em; color: #fff; text-decoration: none; }
.badge { background: #0c4a6e; color: #bae6fd; font-size: 0.72rem; font-weight: 600;
  padding: 0.25rem 0.7rem; border-radius: 999px; text-transform: uppercase; }
.hero { max-width: 820px; margin: 0 auto; text-align: center; padding: 3.5rem 1.5rem 2rem; }
.hero h1 { font-size: 2.4rem; font-weight: 800; letter-spacing: -0.03em; margin-bottom: 0.75rem; }
.hero p { color: var(--muted); font-size: 1.05rem; }
.container { max-width: 1140px; margin: 0 auto; padding: 1.5rem; }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(270px, 1fr)); gap: 1.5rem; }
.card { background: var(--card); border: 1px solid var(--border); border-radius: 0.9rem;
  padding: 1.4rem; display: flex; flex-direction: column; justify-content: space-between;
  transition: transform 0.15s ease, border-color 0.15s ease; }
.card:hover { transform: translateY(-3px); border-color: var(--accent); }
.sku { font-size: 0.72rem; color: var(--accent); font-weight: 600; text-transform: uppercase; }
.card h3 { font-size: 1.15rem; margin: 0.35rem 0 0.5rem; color: #fff; }
.desc { color: var(--muted); font-size: 0.88rem; margin-bottom: 1.25rem; }
.meta { font-size: 0.78rem; color: var(--muted); margin-bottom: 0.9rem; }
.footer-row { display: flex; justify-content: space-between; align-items: center;
  border-top: 1px solid var(--border); padding-top: 0.9rem; }
.price { font-size: 1.35rem; font-weight: 700; }
.btn { background: var(--accent-strong); color: #fff; text-decoration: none;
  padding: 0.5rem 1rem; border-radius: 0.5rem; font-weight: 600; font-size: 0.88rem;
  border: none; cursor: pointer; }
.btn:hover { background: var(--accent); color: #082f49; }
.order-form { margin: 0; }
"""


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "storefront"


STOREFRONT_TEMPLATES = ("store", "marketplace")


def hash_preview_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


class NicheBuilderService:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        supply_drop: SupplyDropService,
        gate: GovernanceGate,
    ) -> None:
        self.db = db
        self.settings = settings
        self.supply_drop = supply_drop
        self.gate = gate
        self.gate.register_executor("public_publish", self._execute_public_publish)

    def build_storefront(
        self,
        niche: str,
        title: str,
        products: list[dict[str, Any]],
        subtitle: str = "",
        publish: bool = False,
        slug: str | None = None,
        template: str = "store",
    ) -> dict[str, Any]:
        if not products:
            raise ValueError("At least one product is required to build a storefront")
        template_key = (template or "store").strip().lower()
        if template_key not in STOREFRONT_TEMPLATES:
            raise ValueError("template must be 'store' or 'marketplace'")

        slug = _slugify(slug or niche)
        site_dir = self.settings.storefronts_dir / slug
        site_dir.mkdir(parents=True, exist_ok=True)

        registered: list[dict[str, Any]] = []
        for item in products:
            price = float(item.get("price_usd") or 0)
            if price <= 0:
                price = 0.01
            external_url = str(item.get("external_url") or "").strip()
            if template_key == "marketplace":
                if not external_url:
                    raise ValueError(f"Marketplace items require an external_url ({item.get('name')})")
                from .affiliate import validate_destination_url

                external_url = validate_destination_url(external_url)
            prod = self.supply_drop.register_product(
                name=str(item["name"]),
                price_usd=price,
                supplier=str(item.get("supplier", "")),
                category=str(item.get("category") or niche),
                description=str(item.get("description", "")),
                storefront_slug=slug,
                sku=item.get("sku"),
                external_url=external_url,
            )
            registered.append(prod)

        cards_html = []
        checkout_action = html.escape(f"/storefronts/{slug}/checkout")
        for prod in registered:
            sku_esc = html.escape(prod["sku"])
            name_esc = html.escape(prod["name"])
            desc_esc = html.escape(prod["description"] or f"Curated {niche} item.")
            sup_esc = html.escape(prod["supplier"] or "Verified Supplier")
            price_str = f"{float(prod['price_usd']):.2f}"
            if template_key == "marketplace":
                href = html.escape(str(prod.get("external_url") or ""), quote=True)
                action_html = (
                    f'<a class="btn" href="{href}" target="_blank" rel="noopener noreferrer nofollow">'
                    "View listing</a>"
                )
            else:
                action_html = f"""<form class="order-form" method="post" action="{checkout_action}">
      <input type="hidden" name="sku" value="{sku_esc}">
      <button class="btn" type="submit" data-sku="{sku_esc}">Order</button>
    </form>"""
            cards_html.append(
                f"""<article class="card">
  <div>
    <span class="sku">{sku_esc}</span>
    <h3>{name_esc}</h3>
    <p class="desc">{desc_esc}</p>
    <div class="meta">Supplier: {sup_esc}</div>
  </div>
  <div class="footer-row">
    <span class="price">&#36;{price_str}</span>
    {action_html}
  </div>
</article>"""
            )

        title_esc = html.escape(title)
        subtitle_esc = html.escape(subtitle or f"Curated {niche} catalog powered by ARME v2.")
        niche_esc = html.escape(niche)
        page_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title_esc}</title>
  <style>{STORE_CSS}</style>
</head>
<body>
  <header>
    <a class="brand" href="#">{title_esc}</a>
    <span class="badge">{niche_esc}</span>
  </header>
  <section class="hero">
    <h1>{title_esc}</h1>
    <p>{subtitle_esc}</p>
  </section>
  <main class="container">
    <div class="grid">
      {"".join(cards_html)}
    </div>
  </main>
</body>
</html>
"""
        html_path = site_dir / "index.html"
        catalog_path = site_dir / "catalog.json"
        html_path.write_text(page_html, encoding="utf-8")
        catalog_path.write_text(
            json.dumps(
                {
                    "slug": slug,
                    "niche": niche,
                    "title": title,
                    "subtitle": subtitle,
                    "template": template_key,
                    "products": registered,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        now = utc_now()
        preview_token = self._ensure_preview_token(slug)
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO storefronts
                    (slug, niche, title, subtitle, product_count, status, html_path, catalog_path,
                     preview_token_hash, template, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET
                    niche=excluded.niche,
                    title=excluded.title,
                    subtitle=excluded.subtitle,
                    product_count=excluded.product_count,
                    html_path=excluded.html_path,
                    catalog_path=excluded.catalog_path,
                    preview_token_hash=excluded.preview_token_hash,
                    template=excluded.template,
                    updated_at=excluded.updated_at
                """,
                (
                    slug,
                    niche,
                    title,
                    subtitle,
                    len(registered),
                    str(html_path),
                    str(catalog_path),
                    hash_preview_token(preview_token),
                    template_key,
                    now,
                    now,
                ),
            )

        storefront = self.get_storefront(slug)
        result: dict[str, Any] = {
            "storefront": storefront,
            "products": registered,
            "preview_url": f"/storefronts/{slug}/index.html?preview_token={preview_token}",
            "preview_token": preview_token,
        }

        if publish:
            approval = self.gate.request_approval(
                action_type="public_publish",
                module="niche_builder",
                summary=f"Publish storefront '{title}' ({slug}) publicly with {len(registered)} products",
                payload={"slug": slug, "title": title},
                estimated_cost_usd=0.0,
            )
            result["publish_status"] = "approval_required"
            result["approval"] = approval
        return result

    def _execute_public_publish(self, payload: dict[str, Any], approval_id: str) -> dict[str, Any]:
        slug = payload["slug"]
        with self.db.session() as conn:
            conn.execute(
                "UPDATE storefronts SET status = 'published', updated_at = ? WHERE slug = ?",
                (utc_now(), slug),
            )
        log.info("Storefront published", extra={"extra_fields": {"slug": slug, "approval_id": approval_id}})
        return {"slug": slug, "status": "published", "preview_url": f"/storefronts/{slug}/index.html"}

    def _ensure_preview_token(self, slug: str) -> str:
        """Mint a preview token for this build. Rebuilds rotate the token."""
        return secrets.token_urlsafe(24)

    def rotate_preview_token(self, slug: str) -> str:
        token = secrets.token_urlsafe(24)
        with self.db.session() as conn:
            conn.execute(
                "UPDATE storefronts SET preview_token_hash = ?, updated_at = ? WHERE slug = ?",
                (hash_preview_token(token), utc_now(), slug),
            )
        return token

    def preview_token_matches(self, slug: str, token: str) -> bool:
        if not token:
            return False
        with self.db.session() as conn:
            row = conn.execute(
                "SELECT preview_token_hash FROM storefronts WHERE slug = ?",
                (slug,),
            ).fetchone()
        if not row:
            return False
        stored = str(row["preview_token_hash"] or "")
        if not stored:
            return False
        return secrets.compare_digest(stored, hash_preview_token(token))

    def get_storefront(self, slug: str) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM storefronts WHERE slug = ?", (slug,)).fetchone()
            if not row:
                return None
            data = dict(row)
            data.pop("preview_token_hash", None)
            return data

    def list_storefronts(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute("SELECT * FROM storefronts ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
            out = []
            for r in rows:
                data = dict(r)
                data.pop("preview_token_hash", None)
                out.append(data)
            return out

    def read_storefront_html(self, slug: str) -> str | None:
        sf = self.get_storefront(slug)
        if not sf:
            return None
        path = Path(sf["html_path"])
        return path.read_text(encoding="utf-8") if path.exists() else None

    def public_checkout_allowed(self, slug: str, sku: str) -> dict[str, Any]:
        sf = self.get_storefront(slug)
        if not sf:
            raise KeyError("Storefront not found")
        if sf["status"] != "published":
            raise PermissionError("Storefront is not published")
        if str(sf.get("template") or "store") == "marketplace":
            raise PermissionError("Marketplace storefronts link out and do not accept checkout")
        product = self.supply_drop.get_product(sku)
        if not product or str(product.get("storefront_slug") or "") != slug:
            raise KeyError(f"Product SKU '{sku}' is not sold on this storefront")
        return product

    def status(self) -> dict[str, Any]:
        with self.db.session() as conn:
            total = conn.execute("SELECT COUNT(*) FROM storefronts").fetchone()[0]
            published = conn.execute("SELECT COUNT(*) FROM storefronts WHERE status = 'published'").fetchone()[0]
        return {
            "module": "niche_builder",
            "healthy": True,
            "storefronts_total": int(total),
            "storefronts_published": int(published),
        }

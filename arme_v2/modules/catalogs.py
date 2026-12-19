"""Product catalogs with CSV import for Niche Builder storefronts."""

from __future__ import annotations

import csv
import io
from typing import Any

from ..db import Database, utc_now
from .affiliate import validate_destination_url

CATALOG_CSV_FIELDS = (
    "name",
    "price_usd",
    "sku",
    "supplier",
    "category",
    "description",
    "external_url",
)


class CatalogService:
    def __init__(self, db: Database) -> None:
        self.db = db

    def create_catalog(self, name: str, source: str = "manual") -> dict[str, Any]:
        cleaned = (name or "").strip()
        if not cleaned:
            raise ValueError("Catalog name is required")
        now = utc_now()
        with self.db.session() as conn:
            cur = conn.execute(
                """
                INSERT INTO catalogs (name, source, item_count, created_at, updated_at)
                VALUES (?, ?, 0, ?, ?)
                """,
                (cleaned, source or "manual", now, now),
            )
            catalog_id = int(cur.lastrowid)
        return self.get_catalog(catalog_id)  # type: ignore[return-value]

    def get_catalog(self, catalog_id: int) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM catalogs WHERE id = ?", (int(catalog_id),)).fetchone()
            return dict(row) if row else None

    def list_catalogs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM catalogs ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_items(self, catalog_id: int) -> list[dict[str, Any]]:
        if not self.get_catalog(catalog_id):
            raise KeyError(f"Catalog {catalog_id} not found")
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM catalog_items WHERE catalog_id = ? ORDER BY id ASC",
                (int(catalog_id),),
            ).fetchall()
            return [dict(r) for r in rows]

    def add_item(
        self,
        catalog_id: int,
        name: str,
        price_usd: float,
        sku: str = "",
        supplier: str = "",
        category: str = "",
        description: str = "",
        external_url: str = "",
    ) -> dict[str, Any]:
        if not self.get_catalog(catalog_id):
            raise KeyError(f"Catalog {catalog_id} not found")
        item = self._normalize_item(
            {
                "name": name,
                "price_usd": price_usd,
                "sku": sku,
                "supplier": supplier,
                "category": category,
                "description": description,
                "external_url": external_url,
            }
        )
        now = utc_now()
        with self.db.session() as conn:
            cur = conn.execute(
                """
                INSERT INTO catalog_items
                    (catalog_id, sku, name, price_usd, supplier, category, description, external_url, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(catalog_id),
                    item["sku"],
                    item["name"],
                    item["price_usd"],
                    item["supplier"],
                    item["category"],
                    item["description"],
                    item["external_url"],
                    now,
                ),
            )
            item_id = int(cur.lastrowid)
            self._refresh_count(conn, catalog_id)
            row = conn.execute("SELECT * FROM catalog_items WHERE id = ?", (item_id,)).fetchone()
            return dict(row)

    def import_csv(self, catalog_id: int, csv_text: str, *, replace: bool = False) -> dict[str, Any]:
        if not self.get_catalog(catalog_id):
            raise KeyError(f"Catalog {catalog_id} not found")
        text = (csv_text or "").strip()
        if not text:
            raise ValueError("CSV content is required")
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            raise ValueError("CSV header row is required")
        headers = {h.strip().lower() for h in reader.fieldnames if h}
        if "name" not in headers:
            raise ValueError("CSV must include a 'name' column")

        parsed: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for idx, raw in enumerate(reader, start=2):
            row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
            try:
                parsed.append(self._normalize_item(row))
            except ValueError as exc:
                errors.append({"line": idx, "error": str(exc)})

        if not parsed and errors:
            raise ValueError("No valid catalog rows found: " + errors[0]["error"])

        now = utc_now()
        with self.db.session() as conn:
            if replace:
                conn.execute("DELETE FROM catalog_items WHERE catalog_id = ?", (int(catalog_id),))
            for item in parsed:
                conn.execute(
                    """
                    INSERT INTO catalog_items
                        (catalog_id, sku, name, price_usd, supplier, category, description, external_url, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(catalog_id),
                        item["sku"],
                        item["name"],
                        item["price_usd"],
                        item["supplier"],
                        item["category"],
                        item["description"],
                        item["external_url"],
                        now,
                    ),
                )
            conn.execute(
                "UPDATE catalogs SET source = 'csv', updated_at = ? WHERE id = ?",
                (now, int(catalog_id)),
            )
            self._refresh_count(conn, catalog_id)

        return {
            "catalog": self.get_catalog(catalog_id),
            "imported": len(parsed),
            "errors": errors,
            "items": self.list_items(catalog_id),
        }

    def products_for_storefront(self, catalog_id: int) -> list[dict[str, Any]]:
        items = self.list_items(catalog_id)
        if not items:
            raise ValueError(f"Catalog {catalog_id} has no items")
        products = []
        for item in items:
            products.append(
                {
                    "name": item["name"],
                    "price_usd": float(item["price_usd"] or 0) or 0.01,
                    "sku": item["sku"] or None,
                    "supplier": item["supplier"],
                    "category": item["category"],
                    "description": item["description"],
                    "external_url": item["external_url"],
                }
            )
        return products

    @staticmethod
    def _normalize_item(raw: dict[str, Any]) -> dict[str, Any]:
        name = str(raw.get("name") or "").strip()
        if not name:
            raise ValueError("Each catalog item needs a name")
        price_raw = raw.get("price_usd", 0)
        try:
            price = float(price_raw or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid price_usd for '{name}'") from exc
        if price < 0:
            raise ValueError(f"price_usd cannot be negative for '{name}'")
        external_url = str(raw.get("external_url") or "").strip()
        if external_url:
            external_url = validate_destination_url(external_url)
        return {
            "name": name,
            "price_usd": round(price, 2),
            "sku": str(raw.get("sku") or "").strip(),
            "supplier": str(raw.get("supplier") or "").strip(),
            "category": str(raw.get("category") or "").strip(),
            "description": str(raw.get("description") or "").strip(),
            "external_url": external_url,
        }

    @staticmethod
    def _refresh_count(conn: Any, catalog_id: int) -> None:
        count = conn.execute(
            "SELECT COUNT(*) FROM catalog_items WHERE catalog_id = ?",
            (int(catalog_id),),
        ).fetchone()[0]
        conn.execute(
            "UPDATE catalogs SET item_count = ?, updated_at = ? WHERE id = ?",
            (int(count), utc_now(), int(catalog_id)),
        )

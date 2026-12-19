"""Local Sweep — Real Google Places lead discovery with explicit mock mode.

Upgraded from OG ARME's claude-local_sweep.py:
- Uses real Google Places Text Search & Details APIs when GOOGLE_PLACES_API_KEY is set
- Clean, explicitly labeled mock mode when no API key is configured (zero deceptive stubs)
- Supports targeting_mode: 'all', 'no_website', or 'needs_upgrade' (fixing OG's empty-results issue)
- Persists all discovered leads into SQLite
- Deduplicates on normalized business name + address so re-running a sweep does not clone rows
"""

from __future__ import annotations

from typing import Any

import httpx

from ..config import Settings
from ..db import Database, normalize_lead_key, utc_now
from ..logging_utils import get_logger

log = get_logger("arme_v2.local_sweep")

MAX_SWEEP_RESULTS = 20
LEAD_STATUSES = ("new", "contacted", "replied", "won", "lost")


class LocalSweepService:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    def sweep(
        self,
        location: str,
        keyword: str,
        max_results: int = 10,
        targeting_mode: str = "all",
    ) -> dict[str, Any]:
        limit = max(1, min(int(max_results), MAX_SWEEP_RESULTS))
        mode_key = targeting_mode.lower()
        if mode_key not in ("all", "no_website", "needs_upgrade"):
            raise ValueError("targeting_mode must be 'all', 'no_website', or 'needs_upgrade'")

        if not self.settings.google_places_api_key:
            candidates = self._mock_candidates(location, keyword, limit)
            source_mode = "mock"
        else:
            candidates = self._live_places_search(location, keyword, limit)
            source_mode = "live"

        filtered: list[dict[str, Any]] = []
        for item in candidates:
            has_web = bool(item.get("website"))
            if mode_key == "no_website" and has_web:
                continue
            if mode_key == "needs_upgrade":
                # Keep businesses with no website OR non-HTTPS / basic social links.
                web = str(item.get("website", ""))
                if has_web and web.startswith("https://") and "facebook.com" not in web.lower():
                    continue

            score = "High" if (not has_web and item.get("phone")) else ("Medium" if item.get("phone") else "Low")
            lead = {
                "name": item["name"],
                "address": item.get("address", location),
                "phone": item.get("phone", ""),
                "website": item.get("website", ""),
                "email": item.get("email", ""),
                "has_website": has_web,
                "score": score,
                "targeting_mode": mode_key,
                "source_mode": source_mode,
                "location": location,
                "keyword": keyword,
                "status": "new",
                "notes": "",
                "created_at": utc_now(),
            }
            lead["dedupe_key"] = normalize_lead_key(lead["name"], lead["address"])
            filtered.append(lead)

        saved: list[dict[str, Any]] = []
        skipped = 0
        with self.db.session() as conn:
            for lead in filtered:
                existing = conn.execute(
                    "SELECT id FROM leads WHERE dedupe_key = ?",
                    (lead["dedupe_key"],),
                ).fetchone()
                if existing:
                    skipped += 1
                    continue
                cur = conn.execute(
                    """
                    INSERT INTO leads
                        (name, address, phone, website, email, has_website, score, targeting_mode,
                         source_mode, location, keyword, status, notes, dedupe_key, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', '', ?, ?)
                    """,
                    (
                        lead["name"],
                        lead["address"],
                        lead["phone"],
                        lead["website"],
                        lead["email"],
                        1 if lead["has_website"] else 0,
                        lead["score"],
                        lead["targeting_mode"],
                        lead["source_mode"],
                        lead["location"],
                        lead["keyword"],
                        lead["dedupe_key"],
                        lead["created_at"],
                    ),
                )
                lead["id"] = int(cur.lastrowid)
                saved.append(lead)

        return {
            "source_mode": source_mode,
            "targeting_mode": mode_key,
            "total_scanned": len(candidates),
            "leads_saved": len(saved),
            "leads_skipped_duplicate": skipped,
            "leads": saved,
        }

    def _live_places_search(self, location: str, keyword: str, limit: int) -> list[dict[str, Any]]:
        key = self.settings.google_places_api_key
        search_resp = httpx.get(
            "https://maps.googleapis.com/maps/api/place/textsearch/json",
            params={"query": f"{keyword} in {location}", "key": key},
            timeout=10.0,
        )
        search_resp.raise_for_status()
        results = search_resp.json().get("results", [])[:limit]

        out: list[dict[str, Any]] = []
        for place in results:
            place_id = place.get("place_id")
            if not place_id:
                continue
            detail_resp = httpx.get(
                "https://maps.googleapis.com/maps/api/place/details/json",
                params={
                    "place_id": place_id,
                    "fields": "name,formatted_address,website,formatted_phone_number",
                    "key": key,
                },
                timeout=10.0,
            )
            detail_resp.raise_for_status()
            detail = detail_resp.json().get("result", {})
            out.append(
                {
                    "name": detail.get("name", place.get("name", "Unknown")),
                    "address": detail.get("formatted_address", place.get("formatted_address", location)),
                    "phone": detail.get("formatted_phone_number", ""),
                    "website": detail.get("website", ""),
                }
            )
        return out

    @staticmethod
    def _mock_candidates(location: str, keyword: str, limit: int) -> list[dict[str, Any]]:
        """Explicitly labeled mock records for offline/CloudShell testing when no API key is set."""
        templates = [
            (f"{keyword.title()} Pros of {location} (Mock)", "(555) 010-1001", ""),
            (f"Desert {keyword.title()} Co. (Mock)", "(555) 010-1002", "http://legacy-example.test"),
            (f"Valley {keyword.title()} Supply (Mock)", "(555) 010-1003", "https://modern-example.test"),
            (f"Premier {keyword.title()} Group (Mock)", "", ""),
        ]
        items: list[dict[str, Any]] = []
        for idx in range(min(limit, len(templates))):
            name, phone, website = templates[idx]
            items.append({"name": name, "address": f"{100 + idx * 10} Main St, {location}", "phone": phone, "website": website})
        return items

    def list_leads(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute("SELECT * FROM leads ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def get_lead(self, lead_id: int) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM leads WHERE id = ?", (int(lead_id),)).fetchone()
            return dict(row) if row else None

    def get_leads_by_ids(self, lead_ids: list[int]) -> list[dict[str, Any]]:
        if not lead_ids:
            return []
        placeholders = ",".join("?" for _ in lead_ids)
        with self.db.session() as conn:
            rows = conn.execute(
                f"SELECT * FROM leads WHERE id IN ({placeholders})",
                tuple(int(i) for i in lead_ids),
            ).fetchall()
        by_id = {int(r["id"]): dict(r) for r in rows}
        return [by_id[i] for i in lead_ids if i in by_id]

    def update_lead(self, lead_id: int, **fields: Any) -> dict[str, Any]:
        lead = self.get_lead(lead_id)
        if not lead:
            raise KeyError(f"Lead {lead_id} not found")
        allowed = {"email", "status", "notes", "phone", "website", "name", "address"}
        updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
        if "status" in updates:
            status = str(updates["status"]).strip().lower()
            if status not in LEAD_STATUSES:
                raise ValueError("status must be one of: new, contacted, replied, won, lost")
            updates["status"] = status
        if "email" in updates:
            updates["email"] = str(updates["email"]).strip()
        if "notes" in updates:
            updates["notes"] = str(updates["notes"])
        if "name" in updates or "address" in updates:
            name = str(updates.get("name", lead["name"]))
            address = str(updates.get("address", lead["address"]))
            updates["name"] = name
            updates["address"] = address
            updates["dedupe_key"] = normalize_lead_key(name, address)
        if updates:
            sets = ", ".join(f"{k} = ?" for k in updates)
            try:
                with self.db.session() as conn:
                    conn.execute(f"UPDATE leads SET {sets} WHERE id = ?", (*updates.values(), int(lead_id)))
            except Exception as exc:
                if "UNIQUE" in str(exc).upper():
                    raise ValueError("Another lead already exists with that business name and address") from exc
                raise
        return self.get_lead(lead_id)  # type: ignore[return-value]

    def mark_contacted(self, lead_id: int) -> None:
        with self.db.session() as conn:
            conn.execute(
                "UPDATE leads SET status = 'contacted' WHERE id = ? AND status = 'new'",
                (int(lead_id),),
            )

    def status(self) -> dict[str, Any]:
        with self.db.session() as conn:
            total = conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
        return {
            "module": "local_sweep",
            "healthy": True,
            "mode": "live" if self.settings.google_places_api_key else "mock",
            "api_key_configured": bool(self.settings.google_places_api_key),
            "leads_count": int(total),
        }

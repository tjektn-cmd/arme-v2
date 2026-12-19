"""Local Sweep — Real Google Places lead discovery with explicit mock mode.

Upgraded from OG ARME's claude-local_sweep.py:
- Uses real Google Places Text Search & Details APIs when GOOGLE_PLACES_API_KEY is set
- Clean, explicitly labeled mock mode when no API key is configured (zero deceptive stubs)
- Supports targeting_mode: 'all', 'no_website', or 'needs_upgrade' (fixing OG's empty-results issue)
- Persists all discovered leads into SQLite
"""

from __future__ import annotations

from typing import Any

import httpx

from ..config import Settings
from ..db import Database, utc_now
from ..logging_utils import get_logger

log = get_logger("arme_v2.local_sweep")

MAX_SWEEP_RESULTS = 20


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
                "has_website": has_web,
                "score": score,
                "targeting_mode": mode_key,
                "source_mode": source_mode,
                "location": location,
                "keyword": keyword,
                "created_at": utc_now(),
            }
            filtered.append(lead)

        with self.db.session() as conn:
            for lead in filtered:
                conn.execute(
                    """
                    INSERT INTO leads
                        (name, address, phone, website, has_website, score, targeting_mode, source_mode, location, keyword, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        lead["name"],
                        lead["address"],
                        lead["phone"],
                        lead["website"],
                        1 if lead["has_website"] else 0,
                        lead["score"],
                        lead["targeting_mode"],
                        lead["source_mode"],
                        lead["location"],
                        lead["keyword"],
                        lead["created_at"],
                    ),
                )

        return {
            "source_mode": source_mode,
            "targeting_mode": mode_key,
            "total_scanned": len(candidates),
            "leads_saved": len(filtered),
            "leads": filtered,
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

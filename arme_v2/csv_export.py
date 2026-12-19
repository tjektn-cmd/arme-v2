"""CSV export helpers for operator downloads."""

from __future__ import annotations

import csv
import io
from typing import Any, Iterable


def rows_to_csv(rows: Iterable[dict[str, Any]], fieldnames: list[str]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: row.get(k, "") for k in fieldnames})
    return buf.getvalue()


LEAD_CSV_FIELDS = [
    "id",
    "name",
    "address",
    "phone",
    "website",
    "email",
    "score",
    "status",
    "notes",
    "has_website",
    "targeting_mode",
    "source_mode",
    "location",
    "keyword",
    "created_at",
]

CLICK_CSV_FIELDS = [
    "id",
    "link_id",
    "slug",
    "referrer",
    "user_agent",
    "utm_source",
    "utm_campaign",
    "clicked_at",
]

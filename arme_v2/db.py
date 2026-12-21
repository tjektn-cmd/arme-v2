"""SQLite database layer (WAL mode) for ARME v2."""

from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS storefronts (
    slug TEXT PRIMARY KEY,
    niche TEXT NOT NULL,
    title TEXT NOT NULL,
    subtitle TEXT NOT NULL DEFAULT '',
    product_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'draft',
    html_path TEXT NOT NULL,
    catalog_path TEXT NOT NULL,
    preview_token_hash TEXT NOT NULL DEFAULT '',
    template TEXT NOT NULL DEFAULT 'store',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS products (
    sku TEXT PRIMARY KEY,
    storefront_slug TEXT,
    name TEXT NOT NULL,
    price_usd REAL NOT NULL,
    supplier TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    external_url TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    sku TEXT NOT NULL,
    product_name TEXT NOT NULL,
    amount_usd REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'usd',
    provider TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    checkout_url TEXT NOT NULL DEFAULT '',
    approval_id TEXT,
    external_id TEXT NOT NULL DEFAULT '',
    storefront_slug TEXT NOT NULL DEFAULT '',
    paid_at TEXT,
    lead_id INTEGER,
    order_kind TEXT NOT NULL DEFAULT 'product',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    address TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    website TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    has_website INTEGER NOT NULL DEFAULT 0,
    score TEXT NOT NULL DEFAULT 'Medium',
    targeting_mode TEXT NOT NULL DEFAULT 'all',
    source_mode TEXT NOT NULL DEFAULT 'mock',
    location TEXT NOT NULL DEFAULT '',
    keyword TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'new',
    notes TEXT NOT NULL DEFAULT '',
    dedupe_key TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outreach_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient TEXT NOT NULL,
    recipient_name TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    approval_id TEXT,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outreach_suppressions (
    email TEXT PRIMARY KEY,
    reason TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'operator',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payment_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    event_id TEXT NOT NULL,
    order_id TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE(provider, event_id)
);

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    action_type TEXT NOT NULL,
    module TEXT NOT NULL,
    summary TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'pending',
    decision_note TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    decided_at TEXT
);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    id TEXT PRIMARY KEY,
    pipeline_name TEXT NOT NULL,
    status TEXT NOT NULL,
    metrics_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS spend_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    module TEXT NOT NULL,
    description TEXT NOT NULL,
    amount_usd REAL NOT NULL,
    approval_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS watchdog_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    disk_percent REAL NOT NULL,
    disk_free_gb REAL NOT NULL,
    daily_spend_usd REAL NOT NULL,
    status TEXT NOT NULL,
    alerts_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS affiliate_programs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL DEFAULT '',
    target_trade TEXT NOT NULL DEFAULT '',
    signup_url TEXT NOT NULL DEFAULT '',
    commission_summary TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS affiliate_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    program_id INTEGER,
    label TEXT NOT NULL DEFAULT '',
    destination_url TEXT NOT NULL DEFAULT 'unconfigured',
    is_configured INTEGER NOT NULL DEFAULT 0,
    click_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    FOREIGN KEY (program_id) REFERENCES affiliate_programs(id)
);

CREATE TABLE IF NOT EXISTS affiliate_clicks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    link_id INTEGER NOT NULL,
    slug TEXT NOT NULL,
    referrer TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    utm_source TEXT NOT NULL DEFAULT '',
    utm_campaign TEXT NOT NULL DEFAULT '',
    clicked_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS affiliate_guides (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    trade_niche TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    html_content TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft',
    red_team_passed INTEGER NOT NULL DEFAULT 0,
    red_team_notes TEXT NOT NULL DEFAULT '',
    approval_id TEXT,
    created_at TEXT NOT NULL,
    published_at TEXT
);

CREATE TABLE IF NOT EXISTS cortex_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role TEXT NOT NULL,
    topic TEXT NOT NULL DEFAULT '',
    entry TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS catalogs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    item_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS catalog_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    catalog_id INTEGER NOT NULL,
    sku TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    price_usd REAL NOT NULL DEFAULT 0,
    supplier TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    external_url TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (catalog_id) REFERENCES catalogs(id)
);

CREATE TABLE IF NOT EXISTS revenue_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    amount_usd REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'usd',
    description TEXT NOT NULL DEFAULT '',
    affiliate_slug TEXT NOT NULL DEFAULT '',
    guide_slug TEXT NOT NULL DEFAULT '',
    utm_source TEXT NOT NULL DEFAULT '',
    lead_id INTEGER,
    order_id TEXT NOT NULL DEFAULT '',
    occurred_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS module_toggles (
    module TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS morning_briefs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS telegram_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS social_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guide_slug TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'generic',
    body TEXT NOT NULL,
    utm_url TEXT NOT NULL DEFAULT '',
    red_team_passed INTEGER NOT NULL DEFAULT 0,
    red_team_notes TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft',
    approval_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduled_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    job_type TEXT NOT NULL,
    interval_seconds INTEGER NOT NULL DEFAULT 3600,
    enabled INTEGER NOT NULL DEFAULT 1,
    payload_json TEXT NOT NULL DEFAULT '{}',
    last_run_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduled_job_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    job_type TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    FOREIGN KEY (job_id) REFERENCES scheduled_jobs(id)
);

CREATE TABLE IF NOT EXISTS offer_leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    offer_slug TEXT NOT NULL DEFAULT 'highlevel',
    name TEXT NOT NULL,
    business_name TEXT NOT NULL,
    trade TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL,
    phone TEXT NOT NULL DEFAULT '',
    highlevel_signup_confirmed INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'new',
    created_at TEXT NOT NULL
);

-- Zero-inventory Dropship Product & Margin Scout. CREATE TABLE IF NOT EXISTS keeps
-- existing databases and data intact on upgrade.
CREATE TABLE IF NOT EXISTS dropship_products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    niche TEXT NOT NULL DEFAULT '',
    supplier_platform TEXT NOT NULL DEFAULT '',
    supplier_url TEXT NOT NULL DEFAULT '',
    unit_cost_usd REAL NOT NULL DEFAULT 0.0,
    shipping_cost_usd REAL NOT NULL DEFAULT 0.0,
    sale_price_usd REAL NOT NULL,
    payment_fee_pct REAL NOT NULL DEFAULT 2.9,
    payment_fee_fixed_usd REAL NOT NULL DEFAULT 0.30,
    ad_cpa_usd REAL NOT NULL DEFAULT 12.0,
    return_rate_pct REAL NOT NULL DEFAULT 5.0,
    shipping_days INTEGER NOT NULL DEFAULT 7,
    landed_cost_usd REAL NOT NULL DEFAULT 0.0,
    payment_fee_usd REAL NOT NULL DEFAULT 0.0,
    return_buffer_usd REAL NOT NULL DEFAULT 0.0,
    net_profit_usd REAL NOT NULL DEFAULT 0.0,
    net_margin_pct REAL NOT NULL DEFAULT 0.0,
    breakeven_roas REAL,
    verdict TEXT NOT NULL DEFAULT 'reject',
    verdict_reasons_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'scouted',
    product_copy_json TEXT,
    ad_hooks_json TEXT,
    copy_generation_mode TEXT,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dropship_products_verdict ON dropship_products (verdict, status);

-- Crew research swarm (parallel research workers). CREATE TABLE IF NOT EXISTS keeps
-- existing databases and data intact on upgrade.
CREATE TABLE IF NOT EXISTS crew_research_plans (
    id TEXT PRIMARY KEY,
    trade_niche TEXT NOT NULL DEFAULT '',
    objective TEXT NOT NULL DEFAULT '',
    briefs_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'planned',
    guide_slug TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    source_path TEXT NOT NULL DEFAULT '',
    manifest_json TEXT NOT NULL DEFAULT '{}',
    target_duration_seconds INTEGER NOT NULL DEFAULT 3600,
    cta_path TEXT NOT NULL DEFAULT '',
    utm_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'planned',
    dry_run INTEGER NOT NULL DEFAULT 1,
    ffmpeg_command TEXT NOT NULL DEFAULT '[]',
    output_path TEXT NOT NULL DEFAULT '',
    red_team_passed INTEGER NOT NULL DEFAULT 0,
    red_team_notes TEXT NOT NULL DEFAULT '',
    approval_id TEXT,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS crew_research_artifacts (
    id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    worker_role TEXT NOT NULL,
    file_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    generation_mode TEXT NOT NULL DEFAULT 'template',
    claim_count INTEGER NOT NULL DEFAULT 0,
    summary_line TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_crew_research_artifacts_plan ON crew_research_artifacts (plan_id);
CREATE INDEX IF NOT EXISTS idx_crew_research_plans_created ON crew_research_plans (created_at);

-- Closed-loop UTM attribution (funnel events for kill-or-scale scoring).
-- CREATE TABLE IF NOT EXISTS keeps existing databases and data intact on upgrade.
CREATE TABLE IF NOT EXISTS utm_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    target_path TEXT NOT NULL DEFAULT '',
    slug TEXT NOT NULL DEFAULT '',
    utm_source TEXT NOT NULL DEFAULT 'direct',
    utm_medium TEXT NOT NULL DEFAULT '',
    utm_campaign TEXT NOT NULL DEFAULT '',
    utm_content TEXT NOT NULL DEFAULT '',
    utm_term TEXT NOT NULL DEFAULT '',
    revenue_usd REAL NOT NULL DEFAULT 0.0,
    referrer TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_utm_events_campaign ON utm_events (utm_campaign, event_type, created_at);
CREATE INDEX IF NOT EXISTS idx_utm_events_source_content ON utm_events (utm_source, utm_content);
CREATE INDEX IF NOT EXISTS idx_utm_events_created ON utm_events (created_at);

CREATE TABLE IF NOT EXISTS shorts_scripts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    script TEXT NOT NULL DEFAULT '',
    storyboard_json TEXT NOT NULL DEFAULT '[]',
    captions_json TEXT NOT NULL DEFAULT '[]',
    cta_overlay TEXT NOT NULL DEFAULT '',
    utm_url TEXT NOT NULL DEFAULT '',
    affiliate_slug TEXT NOT NULL DEFAULT '',
    generation TEXT NOT NULL DEFAULT 'template',
    red_team_passed INTEGER NOT NULL DEFAULT 0,
    red_team_notes TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS link_health_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL,
    destination_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    http_status INTEGER NOT NULL DEFAULT 0,
    final_url TEXT NOT NULL DEFAULT '',
    latency_ms INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    checked_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS utm_campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    utm_source TEXT NOT NULL DEFAULT '',
    utm_medium TEXT NOT NULL DEFAULT '',
    utm_campaign TEXT NOT NULL DEFAULT '',
    utm_content TEXT NOT NULL DEFAULT '',
    affiliate_slug TEXT NOT NULL DEFAULT '',
    media_job_id INTEGER,
    postiz_post_id INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS postiz_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER,
    platform TEXT NOT NULL DEFAULT 'youtube',
    content TEXT NOT NULL DEFAULT '',
    utm_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'dry_run',
    dry_run INTEGER NOT NULL DEFAULT 1,
    approval_id TEXT,
    external_id TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    error TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);

-- Autopilot: single-row operator config + chained cycle history.
-- CREATE TABLE IF NOT EXISTS keeps existing databases and data intact on upgrade.
CREATE TABLE IF NOT EXISTS autopilot_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER NOT NULL DEFAULT 0,
    mode TEXT NOT NULL DEFAULT 'semi_autonomous',
    focus TEXT NOT NULL DEFAULT 'highlevel',
    public_base_url TEXT NOT NULL DEFAULT 'https://18-217-138-45.sslip.io',
    daily_posts INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS autopilot_runs (
    id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    focus TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    steps_json TEXT NOT NULL DEFAULT '[]',
    approval_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_autopilot_runs_started ON autopilot_runs (started_at);

"""

# Columns added after the original schema. Applied with ALTER TABLE so existing DBs keep their rows.
_MIGRATION_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "storefronts": [
        ("preview_token_hash", "TEXT NOT NULL DEFAULT ''"),
        ("template", "TEXT NOT NULL DEFAULT 'store'"),
    ],
    "products": [
        ("external_url", "TEXT NOT NULL DEFAULT ''"),
    ],
    "orders": [
        ("external_id", "TEXT NOT NULL DEFAULT ''"),
        ("storefront_slug", "TEXT NOT NULL DEFAULT ''"),
        ("paid_at", "TEXT"),
        ("lead_id", "INTEGER"),
        ("order_kind", "TEXT NOT NULL DEFAULT 'product'"),
    ],
    "leads": [
        ("email", "TEXT NOT NULL DEFAULT ''"),
        ("status", "TEXT NOT NULL DEFAULT 'new'"),
        ("notes", "TEXT NOT NULL DEFAULT ''"),
        ("dedupe_key", "TEXT NOT NULL DEFAULT ''"),
    ],
    "affiliate_clicks": [
        ("utm_medium", "TEXT NOT NULL DEFAULT ''"),
        ("utm_content", "TEXT NOT NULL DEFAULT ''"),
    ],
    "revenue_entries": [
        ("lead_id", "INTEGER"),
        ("order_id", "TEXT NOT NULL DEFAULT ''"),
        ("utm_campaign", "TEXT NOT NULL DEFAULT ''"),
        ("utm_medium", "TEXT NOT NULL DEFAULT ''"),
        ("utm_content", "TEXT NOT NULL DEFAULT ''"),
    ],
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_lead_key(name: str, address: str) -> str:
    """Stable dedupe key from business name + address (case/punctuation insensitive)."""

    def _norm(value: str) -> str:
        cleaned = re.sub(r"[^a-z0-9]+", " ", (value or "").lower())
        return " ".join(cleaned.split())

    return f"{_norm(name)}|{_norm(address)}"


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(r[1]) for r in rows}


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


class Database:
    """Lightweight SQLite wrapper configured with WAL mode and safe concurrency pragmas."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.session() as conn:
            conn.executescript(SCHEMA_SQL)
            self._migrate(conn)

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Add new columns/indexes to existing databases without dropping data."""
        for table, columns in _MIGRATION_COLUMNS.items():
            if not _table_exists(conn, table):
                continue
            existing = _table_columns(conn, table)
            for name, decl in columns:
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")

        if _table_exists(conn, "leads"):
            self._backfill_lead_dedupe_keys(conn)
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_leads_dedupe_key ON leads(dedupe_key) "
                "WHERE dedupe_key != ''"
            )

        if _table_exists(conn, "orders"):
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_external_id ON orders(external_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_lead_id ON orders(lead_id)")

        if _table_exists(conn, "catalog_items"):
            conn.execute("CREATE INDEX IF NOT EXISTS idx_catalog_items_catalog_id ON catalog_items(catalog_id)")
        if _table_exists(conn, "revenue_entries"):
            conn.execute("CREATE INDEX IF NOT EXISTS idx_revenue_affiliate_slug ON revenue_entries(affiliate_slug)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_revenue_guide_slug ON revenue_entries(guide_slug)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_revenue_lead_id ON revenue_entries(lead_id)")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_revenue_order_id ON revenue_entries(order_id) "
                "WHERE order_id != ''"
            )
        if _table_exists(conn, "scheduled_job_runs"):
            conn.execute("CREATE INDEX IF NOT EXISTS idx_scheduled_job_runs_job_id ON scheduled_job_runs(job_id)")
        if _table_exists(conn, "offer_leads"):
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_offer_leads_slug_created ON offer_leads(offer_slug, created_at)"
            )
        if _table_exists(conn, "dropship_products"):
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dropship_products_verdict ON dropship_products (verdict, status)"
            )
        if _table_exists(conn, "crew_research_artifacts"):
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_crew_research_artifacts_plan ON crew_research_artifacts (plan_id)"
            )
        if _table_exists(conn, "crew_research_plans"):
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_crew_research_plans_created ON crew_research_plans (created_at)"
            )
        if _table_exists(conn, "utm_events"):
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_utm_events_campaign ON utm_events (utm_campaign, event_type, created_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_utm_events_source_content ON utm_events (utm_source, utm_content)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_utm_events_created ON utm_events (created_at)")
        if _table_exists(conn, "link_health_checks"):
            conn.execute("CREATE INDEX IF NOT EXISTS idx_link_health_slug ON link_health_checks(slug)")
        if _table_exists(conn, "task_queue"):
            conn.execute("CREATE INDEX IF NOT EXISTS idx_task_queue_status ON task_queue(status)")
        if _table_exists(conn, "utm_campaigns"):
            conn.execute("CREATE INDEX IF NOT EXISTS idx_utm_campaigns_campaign ON utm_campaigns(utm_campaign)")
        if _table_exists(conn, "media_jobs"):
            conn.execute("CREATE INDEX IF NOT EXISTS idx_media_jobs_kind ON media_jobs(kind)")
        if _table_exists(conn, "autopilot_runs"):
            conn.execute("CREATE INDEX IF NOT EXISTS idx_autopilot_runs_started ON autopilot_runs(started_at)")
        if _table_exists(conn, "autopilot_config"):
            row = conn.execute("SELECT id FROM autopilot_config WHERE id = 1").fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO autopilot_config
                        (id, enabled, mode, focus, public_base_url, daily_posts, updated_at)
                    VALUES (1, 0, 'semi_autonomous', 'highlevel', 'https://18-217-138-45.sslip.io', 1, ?)
                    """,
                    (utc_now(),),
                )

    @staticmethod
    def _backfill_lead_dedupe_keys(conn: sqlite3.Connection) -> None:
        rows = conn.execute("SELECT id, name, address, dedupe_key FROM leads ORDER BY id ASC").fetchall()
        used: set[str] = set()
        for row in rows:
            current = str(row["dedupe_key"] or "")
            if current:
                used.add(current)
                continue
            key = normalize_lead_key(str(row["name"]), str(row["address"]))
            if not key or key == "|":
                key = f"lead|{int(row['id'])}"
            if key in used:
                # Preserve historical duplicates; only new inserts are blocked.
                key = f"{key}#{int(row['id'])}"
            conn.execute("UPDATE leads SET dedupe_key = ? WHERE id = ?", (key, int(row["id"])))
            used.add(key)

    def journal_mode(self) -> str:
        with self.session() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]) if row else "unknown"

    def backup_to(self, dest_path: Path) -> Path:
        """Copy a consistent snapshot of this database using SQLite's online backup API."""
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        src = self.connect()
        dst = sqlite3.connect(str(dest_path))
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
            src.close()
        return dest_path

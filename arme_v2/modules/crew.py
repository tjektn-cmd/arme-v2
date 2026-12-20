"""Lightweight Virtual-Company Crew — Cortex memory, Strategist, and Red Team.

Replaces the old ~50-container swarm with three lightweight roles that share one
persistent SQLite memory (cortex_memory):

- Cortex:     shared append-only memory every role reads/writes.
- Strategist: picks affiliate programs for a target trade and drafts an honest,
              HTML-escaped comparison & buying guide (deterministic templates
              when no LLM key is set; optional LLM hook when configured).
- Red Team:   audits a draft guide (FTC disclosure, banned hype/income claims,
              valid internal /go/{slug} links, HTML safety) before Governance.
- Governance: a Red-Team-passed guide is queued as 'publish_affiliate_guide';
              approving it publishes the guide at /guides/{slug}.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

from ..db import Database, utc_now
from ..governance import GovernanceGate
from ..logging_utils import get_logger
from .affiliate import AffiliateService, is_valid_slug, slugify

log = get_logger("arme_v2.crew")

PUBLISH_ACTION = "publish_affiliate_guide"

FTC_DISCLOSURE_TEXT = (
    "Affiliate disclosure: Some links on this page are affiliate links. If you sign up through them, "
    "we may earn a commission at no extra cost to you. This does not change our recommendations."
)

GUIDE_CSS = """
:root { --bg: #0b1120; --card: #19243d; --text: #f1f5f9; --muted: #94a3b8; --accent: #38bdf8;
  --border: #263554; --warn-bg: #3b2f0b; --warn: #fde68a; }
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--bg); color: var(--text); line-height: 1.6; padding-bottom: 4rem; }
.disclosure { background: var(--warn-bg); color: var(--warn); border-bottom: 1px solid #78590f;
  padding: 0.8rem 1.5rem; font-size: 0.9rem; text-align: center; }
main { max-width: 960px; margin: 0 auto; padding: 2rem 1.25rem; }
h1 { font-size: 2rem; margin-bottom: 0.6rem; }
h2 { font-size: 1.3rem; margin: 2rem 0 0.75rem; }
p.lead { color: var(--muted); }
table { width: 100%; border-collapse: collapse; margin-top: 0.5rem; font-size: 0.92rem; }
th, td { text-align: left; vertical-align: top; padding: 0.6rem; border: 1px solid var(--border); }
th { color: var(--muted); font-size: 0.78rem; text-transform: uppercase; }
.btn { display: inline-block; background: #0284c7; color: #fff; text-decoration: none;
  padding: 0.35rem 0.8rem; border-radius: 0.45rem; font-weight: 600; font-size: 0.85rem; }
.soon { color: var(--muted); font-size: 0.82rem; font-style: italic; }
ul { padding-left: 1.25rem; }
footer { color: var(--muted); font-size: 0.8rem; margin-top: 2.5rem; }
"""

# Trade profiles: which program categories matter most + honest buying criteria.
TRADE_PROFILES: dict[str, dict[str, Any]] = {
    "hvac": {
        "label": "HVAC companies",
        "categories": ["Field-service management", "Invoicing & accounting", "Accounting"],
        "criteria": [
            "Dispatching and scheduling for multiple technicians",
            "Estimates, invoices, and online payments from the field",
            "Maintenance-agreement and recurring service tracking",
        ],
    },
    "plumbing": {
        "label": "plumbing businesses",
        "categories": ["Field-service management", "Invoicing & accounting", "Accounting"],
        "criteria": [
            "Fast quoting and job scheduling",
            "Mobile invoicing and card payments on site",
            "Customer history for repeat and emergency calls",
        ],
    },
    "barbershop": {
        "label": "barbershops",
        "categories": ["POS, payments & appointments", "CRM & marketing", "Invoicing & accounting"],
        "criteria": [
            "Online booking and appointment reminders",
            "Card payments, tips, and simple POS",
            "Client rebooking and marketing follow-ups",
        ],
    },
    "auto-repair": {
        "label": "auto repair shops",
        "categories": ["POS, payments & appointments", "Field-service management", "Accounting", "Sales CRM"],
        "criteria": [
            "Estimates, invoices, and payment collection",
            "Customer records and service reminders",
            "Bookkeeping that syncs with your accountant",
        ],
    },
    "general-contractor": {
        "label": "general contractors",
        "categories": ["Field-service management", "Sales CRM", "Accounting", "Invoicing & accounting"],
        "criteria": [
            "Tracking bids and estimates through to signed jobs",
            "Progress invoicing and payment collection",
            "Job costing and bookkeeping",
        ],
    },
    "landscaping": {
        "label": "landscaping companies",
        "categories": ["Field-service management", "Invoicing & accounting", "CRM & marketing"],
        "criteria": [
            "Crew scheduling and recurring maintenance routes",
            "Estimates, invoices, and seasonal contract billing",
            "Customer follow-up for spring and fall cleanups",
        ],
    },
    "cleaning": {
        "label": "cleaning businesses",
        "categories": ["Field-service management", "POS, payments & appointments", "Invoicing & accounting"],
        "criteria": [
            "Recurring job schedules and team assignments",
            "Online booking, reminders, and card payments",
            "Simple invoicing for residential and commercial clients",
        ],
    },
    "salon": {
        "label": "salons",
        "categories": ["POS, payments & appointments", "CRM & marketing", "Invoicing & accounting"],
        "criteria": [
            "Online booking, deposits, and appointment reminders",
            "Card payments, tips, and retail product sales",
            "Client rebooking and marketing follow-ups",
        ],
    },
    "mobile-mechanic": {
        "label": "mobile mechanics",
        "categories": ["Field-service management", "POS, payments & appointments", "Accounting"],
        "criteria": [
            "Dispatching jobs to a van or mobile bay",
            "On-site estimates, invoices, and card payments",
            "Customer history for repeat diagnostic work",
        ],
    },
    "estate-sales": {
        "label": "estate sale companies",
        "categories": ["Sales CRM", "CRM & marketing", "Invoicing & accounting"],
        "criteria": [
            "Tracking consignors, sale dates, and follow-ups",
            "Promoting upcoming sales without hype claims",
            "Settlements, invoices, and simple bookkeeping",
        ],
    },
}

DEFAULT_PROFILE: dict[str, Any] = {
    "label": "small businesses",
    "categories": [],
    "criteria": [
        "Scheduling, quoting, and invoicing in one place",
        "Online payments and bookkeeping",
        "Customer follow-up and marketing",
    ],
}

# Honest, generic pros/cons by category (no invented prices, ratings, or income claims).
CATEGORY_PROS_CONS: dict[str, tuple[str, str]] = {
    "Field-service management": (
        "Scheduling, dispatch, quotes and invoices built for field teams",
        "Monthly subscription; setup takes time to import customers and price books",
    ),
    "Invoicing & accounting": (
        "Simple invoicing, estimates and expense tracking",
        "Lighter on payroll and inventory than full accounting suites",
    ),
    "Accounting": (
        "Widely used bookkeeping that most accountants know",
        "Can be more than a solo operator needs; plan tiers add cost",
    ),
    "POS, payments & appointments": (
        "Booking, reminders, POS and card payments together",
        "Card processing fees apply; some features need paid plans",
    ),
    "CRM & marketing": (
        "Contact management, email follow-ups and marketing tools",
        "Advanced automation usually sits on higher-priced tiers",
    ),
    "Sales CRM": (
        "Visual pipeline for quotes, leads and follow-ups",
        "Not a field-service or accounting tool on its own",
    ),
    "CRM, marketing automation & agency platform": (
        "All-in-one funnels, messaging and automation",
        "Broad feature set has a learning curve",
    ),
}
GENERIC_PROS_CONS = ("Covers common small-business workflows", "Check current pricing and features before committing")

BANNED_PHRASES = [
    "guaranteed income",
    "guaranteed returns",
    "guaranteed profit",
    "get rich",
    "make money fast",
    "passive income",
    "risk-free",
    "risk free",
    "no risk",
    "earn $",
    "make $",
    "you will earn",
    "you'll earn",
    "financial freedom",
    "quit your job",
    "miracle",
    "100% guaranteed",
    "best in the world",
    "#1 rated",
    "act now",
    "limited time only",
    "once in a lifetime",
]

DISCLOSURE_MARKERS = ["affiliate disclosure", "affiliate links", "may earn a commission"]

ALLOWED_TAGS = {
    "html", "head", "meta", "title", "style", "body", "header", "main", "footer", "section",
    "div", "span", "p", "h1", "h2", "h3", "ul", "ol", "li", "table", "thead", "tbody", "tr",
    "th", "td", "a", "strong", "em", "br", "hr", "small",
}
VOID_TAGS = {"meta", "br", "hr"}
SAFE_URL_RE = re.compile(r"^(https?://|/|#)", re.IGNORECASE)
GO_HREF_RE = re.compile(r"^/go/([a-z0-9][a-z0-9-]{0,79})$")


class CortexMemory:
    """Shared persistent memory for all crew roles."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def remember(self, role: str, topic: str, entry: str, outcome: str = "") -> dict[str, Any]:
        with self.db.session() as conn:
            cur = conn.execute(
                "INSERT INTO cortex_memory (role, topic, entry, outcome, created_at) VALUES (?, ?, ?, ?, ?)",
                (role, topic, entry, outcome, utc_now()),
            )
            row_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM cortex_memory WHERE id = ?", (row_id,)).fetchone()
            return dict(row)

    def recall(self, role: str | None = None, topic: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        clauses, params = [], []
        if role:
            clauses.append("role = ?")
            params.append(role)
        if topic:
            clauses.append("topic = ?")
            params.append(topic)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.db.session() as conn:
            rows = conn.execute(
                f"SELECT * FROM cortex_memory {where} ORDER BY id DESC LIMIT ?", (*params, limit)
            ).fetchall()
            return [dict(r) for r in rows]


class _GuideHTMLAuditor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.issues: list[str] = []
        self.go_slugs: list[str] = []
        self.stack: list[str] = []
        self.has_disclosure_attr = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in ALLOWED_TAGS:
            self.issues.append(f"disallowed tag <{tag}>")
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if "data-affiliate-disclosure" in attr_map:
            self.has_disclosure_attr = True
        for key, val in attr_map.items():
            if key.startswith("on"):
                self.issues.append(f"inline event handler '{key}' on <{tag}>")
            if key == "style" and re.search(r"expression|javascript:|url\(", val, re.IGNORECASE):
                self.issues.append(f"unsafe inline style on <{tag}>")
            if key in ("href", "src", "action", "formaction"):
                v = val.strip()
                if not SAFE_URL_RE.match(v):
                    self.issues.append(f"unsafe {key} '{v[:80]}' on <{tag}>")
                if key == "href" and v.startswith("/go/"):
                    m = GO_HREF_RE.match(v)
                    if m:
                        self.go_slugs.append(m.group(1))
                    else:
                        self.issues.append(f"malformed affiliate link '{v[:80]}'")
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS and self.stack and self.stack[-1] == tag:
            self.stack.pop()

    def handle_endtag(self, tag: str) -> None:
        if tag in VOID_TAGS:
            return
        if tag not in ALLOWED_TAGS:
            self.issues.append(f"disallowed closing tag </{tag}>")
            return
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()
        elif tag in self.stack:
            self.issues.append(f"mismatched closing tag </{tag}>")
            while self.stack and self.stack[-1] != tag:
                self.stack.pop()
            if self.stack:
                self.stack.pop()
        else:
            self.issues.append(f"unexpected closing tag </{tag}>")


class CrewService:
    def __init__(
        self,
        db: Database,
        affiliate: AffiliateService,
        gate: GovernanceGate,
        llm_hook: Callable[[str, dict[str, Any]], str | None] | None = None,
        llm_provider: str = "",
        llm_model: str = "",
        llm_client: Any | None = None,
    ) -> None:
        self.db = db
        self.affiliate = affiliate
        self.gate = gate
        self.cortex = CortexMemory(db)
        # Optional LLM hook: (trade, context) -> html | None. Deterministic templates
        # are always used when no hook is configured or the hook returns nothing.
        self.llm_hook = llm_hook
        self.llm_provider = llm_provider
        self.llm_model = llm_model
        self.llm_client = llm_client
        self._swarm_llm_lock = threading.Lock()
        self.copy_hook: Callable[[str, dict[str, Any]], str | None] | None = None
        self.gate.register_executor(PUBLISH_ACTION, self._execute_publish_guide)

    # ---------------------------------------------------------------- strategist
    @staticmethod
    def _profile(trade: str) -> tuple[str, dict[str, Any]]:
        key = slugify(trade)
        aliases = {
            "barber": "barbershop", "barbers": "barbershop",
            "hair-salon": "salon", "beauty-salon": "salon", "salons": "salon",
            "auto": "auto-repair", "mechanic": "auto-repair", "auto-shop": "auto-repair",
            "mobile-mechanics": "mobile-mechanic", "mobilemechanic": "mobile-mechanic",
            "plumber": "plumbing", "contractor": "general-contractor", "contractors": "general-contractor",
            "heating-and-cooling": "hvac",
            "landscape": "landscaping", "landscaper": "landscaping", "landscapers": "landscaping",
            "cleaner": "cleaning", "cleaners": "cleaning", "cleaning-service": "cleaning",
            "estate-sale": "estate-sales", "estate-sale-company": "estate-sales",
        }
        key = aliases.get(key, key)
        return key, TRADE_PROFILES.get(key, DEFAULT_PROFILE)

    def _select_programs(self, profile: dict[str, Any], limit: int = 4) -> list[dict[str, Any]]:
        links = self.affiliate.list_links()
        programs = {p["id"]: p for p in self.affiliate.list_programs()}
        candidates = []
        for link in links:
            prog = programs.get(link["program_id"])
            if not prog:
                continue
            candidates.append({**link, "program": prog})
        prefs = profile["categories"]

        def rank(c: dict[str, Any]) -> tuple[int, int]:
            cat = c["program"]["category"]
            return (prefs.index(cat) if cat in prefs else len(prefs) + 1, c["id"])

        candidates.sort(key=rank)
        if prefs:
            preferred = [c for c in candidates if c["program"]["category"] in prefs]
            # Stay on-trade: only pad with other categories when fewer than 2 fit the trade.
            if len(preferred) >= 2:
                return preferred[:limit]
            rest = [c for c in candidates if c["program"]["category"] not in prefs]
            candidates = preferred + rest
        return candidates[:limit]

    def strategist_generate(self, trade: str, max_programs: int = 4) -> dict[str, Any]:
        trade = (trade or "").strip()
        if not trade:
            raise ValueError("trade is required")
        if not self.affiliate.list_programs():
            self.affiliate.seed_starter_programs()
        trade_key, profile = self._profile(trade)
        selected = self._select_programs(profile, max_programs)
        if not selected:
            raise ValueError("No affiliate programs available; seed the starter catalog first")

        label = profile["label"]
        title = f"Best Small-Business Software for {label[0].upper() + label[1:]}: Comparison & Buying Guide"
        slug_base = f"{trade_key}-software-guide"
        summary = (
            f"A practical comparison of {len(selected)} software options for {label}, "
            "with pros, cons, and what to check before you buy."
        )

        rows = []
        for c in selected:
            prog = c["program"]
            pros, cons = CATEGORY_PROS_CONS.get(prog["category"], GENERIC_PROS_CONS)
            # Always emit the internal tracked link; Red Team blocks publishing while a
            # linked slug is still unconfigured, and /go/{slug} refuses unconfigured links.
            cta = (
                f'<a class="btn" href="/go/{html.escape(c["slug"], quote=True)}" '
                f'rel="sponsored nofollow noopener">Visit {html.escape(prog["name"])}</a>'
            )
            rows.append(
                "<tr>"
                f"<td><strong>{html.escape(prog['name'])}</strong><br><small>{html.escape(prog['category'])}</small></td>"
                f"<td>{html.escape(prog['target_trade'])}</td>"
                f"<td>{html.escape(pros)}</td>"
                f"<td>{html.escape(cons)}</td>"
                f"<td>{cta}</td>"
                "</tr>"
            )
        criteria = "".join(f"<li>{html.escape(x)}</li>" for x in profile["criteria"])
        title_esc = html.escape(title)
        template_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title_esc}</title>
  <style>{GUIDE_CSS}</style>
</head>
<body>
  <div class="disclosure" data-affiliate-disclosure="true">{html.escape(FTC_DISCLOSURE_TEXT)}</div>
  <main>
    <h1>{title_esc}</h1>
    <p class="lead">{html.escape(summary)} Features and pricing change often, so confirm details on each vendor's site.</p>
    <h2>What to look for</h2>
    <ul>{criteria}</ul>
    <h2>Comparison</h2>
    <table>
      <thead><tr><th>Software</th><th>Good fit for</th><th>Pros</th><th>Cons</th><th>Link</th></tr></thead>
      <tbody>
        {"".join(rows)}
      </tbody>
    </table>
    <h2>How to choose</h2>
    <p>Start a free trial where one is offered, test it on a real job or booking, and pick the tool your team will actually use every day.</p>
    <footer>Independent comparison prepared by the ARME v2 crew. Not endorsed by the listed vendors.</footer>
  </main>
</body>
</html>
"""
        generator = "template"
        generation = "template"
        guide_html = template_html
        if self.llm_hook is not None:
            try:
                candidate = self.llm_hook(trade_key, {"title": title, "programs": selected, "profile": profile})
                if candidate:
                    guide_html = candidate
                    generator = "llm"
                    generation = "llm"
                else:
                    generation = "llm_fallback_template"
            except Exception as exc:  # fall back to deterministic template
                generation = "llm_fallback_template"
                log.warning("LLM hook failed; using template", extra={"extra_fields": {"error": str(exc)}})

        with self.db.session() as conn:
            slug = slug_base
            n = 2
            while conn.execute("SELECT id FROM affiliate_guides WHERE slug = ?", (slug,)).fetchone():
                slug = f"{slug_base}-{n}"
                n += 1
            conn.execute(
                """
                INSERT INTO affiliate_guides
                    (slug, title, trade_niche, summary, html_content, status, red_team_passed, red_team_notes, created_at)
                VALUES (?, ?, ?, ?, ?, 'draft', 0, '', ?)
                """,
                (slug, title, trade_key, summary, guide_html, utc_now()),
            )

        rationale = {
            "trade": trade_key,
            "generator": generator,
            "generation": generation,
            "selected": [
                {"program": c["program"]["name"], "slug": c["slug"], "category": c["program"]["category"],
                 "configured": c["is_configured"]}
                for c in selected
            ],
            "reason": (
                f"Ranked programs by relevance to {label} "
                f"(preferred categories: {', '.join(profile['categories']) or 'any'})."
            ),
        }
        memory = self.cortex.remember("strategist", f"guide:{slug}", json.dumps(rationale), "draft_created")
        return {"guide": self.affiliate.get_guide(slug), "rationale": rationale, "cortex_entry": memory}

    # ------------------------------------------------------------------ red team
    def audit_demo_preview(self, html_content: str, outreach_copy: str, preview_url: str = "") -> dict[str, Any]:
        """Audit a demo storefront preview plus outreach copy before Governance."""
        html_lower = (html_content or "").lower()
        copy_lower = (outreach_copy or "").lower()
        checks: dict[str, dict[str, Any]] = {}

        script_hit = "<script" in html_lower or "javascript:" in html_lower
        checks["html_safety"] = {
            "passed": not script_hit,
            "detail": "Preview HTML has no script injection" if not script_hit else "Preview HTML contains script or javascript: URLs",
        }

        text_only = re.sub(r"<style[\s\S]*?</style>", " ", html_lower + " " + copy_lower)
        text_only = re.sub(r"<[^>]+>", " ", text_only)
        hits = [p for p in BANNED_PHRASES if p in text_only]
        checks["no_hype_or_income_claims"] = {
            "passed": not hits,
            "detail": "No banned phrases" if not hits else "Banned/hype phrases found: " + ", ".join(hits),
        }

        preview_ok = bool(preview_url) and preview_url in (outreach_copy or "")
        checks["preview_url_present"] = {
            "passed": preview_ok,
            "detail": "Outreach copy includes the private preview URL" if preview_ok else "Outreach copy is missing the preview URL",
        }

        honest = "preview" in copy_lower or "mockup" in copy_lower or "draft" in copy_lower
        checks["honest_preview_language"] = {
            "passed": honest,
            "detail": "Outreach describes a preview/draft" if honest else "Outreach should describe the storefront as a preview or draft",
        }

        passed = all(c["passed"] for c in checks.values())
        self.cortex.remember(
            "red_team",
            "demo_agency",
            json.dumps({k: v["detail"] for k, v in checks.items()}),
            "pass" if passed else "fail",
        )
        return {"passed": passed, "checks": checks}

    def red_team_audit(self, slug: str) -> dict[str, Any]:
        guide = self.affiliate.get_guide(slug)
        if not guide:
            raise KeyError(f"Guide '{slug}' not found")
        content = str(guide["html_content"])
        lower = content.lower()
        checks: dict[str, dict[str, Any]] = {}

        auditor = _GuideHTMLAuditor()
        auditor.feed(content)
        auditor.close()

        # (a) FTC disclosure
        disclosure_ok = auditor.has_disclosure_attr and any(m in lower for m in DISCLOSURE_MARKERS)
        checks["ftc_disclosure"] = {
            "passed": disclosure_ok,
            "detail": "FTC affiliate disclosure banner present" if disclosure_ok else "Missing FTC affiliate disclosure",
        }

        # (b) banned hype / income claims
        text_only = re.sub(r"<style[\s\S]*?</style>", " ", lower)
        text_only = re.sub(r"<[^>]+>", " ", text_only)
        hits = [p for p in BANNED_PHRASES if p in text_only]
        checks["no_hype_or_income_claims"] = {
            "passed": not hits,
            "detail": "No banned phrases" if not hits else "Banned/hype phrases found: " + ", ".join(hits),
        }

        # (c) internal /go links
        known = {l["slug"]: l for l in self.affiliate.list_links()}
        unknown = sorted({s for s in auditor.go_slugs if s not in known})
        unconfigured = sorted({s for s in auditor.go_slugs if s in known and not known[s]["is_configured"]})
        links_ok = bool(auditor.go_slugs) and not unknown and not unconfigured
        if not auditor.go_slugs:
            detail = "Guide contains no internal /go/{slug} affiliate links"
        elif unknown:
            detail = "Unknown /go links: " + ", ".join(unknown)
        elif unconfigured:
            detail = "Links to unconfigured affiliate slugs: " + ", ".join(unconfigured)
        else:
            detail = f"{len(auditor.go_slugs)} internal /go link(s) valid and configured"
        checks["valid_internal_links"] = {"passed": links_ok, "detail": detail}

        # (e) citation & claim verification (only for guides produced by the research swarm)
        plan_id = self._plan_for_guide(slug, content)
        if plan_id:
            checks["citation_verification"] = self.verify_citations(slug, content, plan_id)

        # (d) HTML safety
        html_issues = list(auditor.issues)
        if auditor.stack:
            html_issues.append("unclosed tags: " + ", ".join(auditor.stack[-5:]))
        checks["html_safety"] = {
            "passed": not html_issues,
            "detail": "HTML clean" if not html_issues else "; ".join(html_issues[:10]),
        }

        passed = all(c["passed"] for c in checks.values())
        notes = json.dumps({"passed": passed, "checks": checks, "audited_at": utc_now()})
        with self.db.session() as conn:
            # Re-auditing invalidates any previous submission state unless already published.
            conn.execute(
                """
                UPDATE affiliate_guides
                SET red_team_passed = ?, red_team_notes = ?,
                    status = CASE WHEN status = 'published' THEN status
                                  WHEN status = 'pending_approval' AND ? = 0 THEN 'draft'
                                  ELSE status END
                WHERE slug = ?
                """,
                (1 if passed else 0, notes, 1 if passed else 0, slug),
            )
        self.cortex.remember(
            "red_team",
            f"guide:{slug}",
            json.dumps({k: v["detail"] for k, v in checks.items()}),
            "pass" if passed else "fail",
        )
        return {"guide": self.affiliate.get_guide(slug), "passed": passed, "checks": checks}

    # ---------------------------------------------------------------- governance
    def submit_for_approval(self, slug: str) -> dict[str, Any]:
        guide = self.affiliate.get_guide(slug)
        if not guide:
            raise KeyError(f"Guide '{slug}' not found")
        if guide["status"] == "published":
            raise ValueError(f"Guide '{slug}' is already published")
        if not guide["red_team_passed"]:
            raise PermissionError(f"Guide '{slug}' has not passed Red Team review")
        if guide["status"] == "pending_approval" and guide.get("approval_id"):
            existing = self.gate.get_approval(guide["approval_id"])
            if existing and existing["status"] == "pending":
                return {"guide": guide, "approval": existing, "already_queued": True}
        approval = self.gate.request_approval(
            action_type=PUBLISH_ACTION,
            module="crew",
            summary=f"Publish affiliate guide '{guide['title']}' ({slug}) at /guides/{slug}",
            payload={"slug": slug, "title": guide["title"]},
            estimated_cost_usd=0.0,
        )
        with self.db.session() as conn:
            conn.execute(
                "UPDATE affiliate_guides SET status = 'pending_approval', approval_id = ? WHERE slug = ?",
                (approval["id"], slug),
            )
        self.cortex.remember("governance", f"guide:{slug}", f"Queued approval {approval['id']}", "pending_approval")
        return {"guide": self.affiliate.get_guide(slug), "approval": approval, "already_queued": False}

    def _execute_publish_guide(self, payload: dict[str, Any], approval_id: str) -> dict[str, Any]:
        slug = payload["slug"]
        guide = self.affiliate.get_guide(slug)
        if not guide:
            raise KeyError(f"Guide '{slug}' not found")
        if not guide["red_team_passed"]:
            raise ValueError(f"Guide '{slug}' no longer passes Red Team review; not publishing")
        with self.db.session() as conn:
            conn.execute(
                "UPDATE affiliate_guides SET status = 'published', published_at = ? WHERE slug = ?",
                (utc_now(), slug),
            )
        self.cortex.remember("governance", f"guide:{slug}", f"Approved via {approval_id}", "published")
        log.info("Affiliate guide published", extra={"extra_fields": {"slug": slug, "approval_id": approval_id}})
        return {"slug": slug, "status": "published", "url": f"/guides/{slug}"}

    def run_loop(self, trade: str, use_swarm: bool = False) -> dict[str, Any]:
        """Strategist -> Red Team -> Governance (queue only; publishing needs human approval)."""
        if use_swarm:
            return self.run_swarm_loop(trade)
        strat = self.strategist_generate(trade)
        slug = strat["guide"]["slug"]
        audit = self.red_team_audit(slug)
        submission = None
        if audit["passed"]:
            submission = self.submit_for_approval(slug)
        return {
            "guide": self.affiliate.get_guide(slug),
            "strategist": strat["rationale"],
            "red_team": {"passed": audit["passed"], "checks": audit["checks"]},
            "approval": submission["approval"] if submission else None,
            "next_step": (
                "Approve the publish_affiliate_guide request in the Governance queue to go live."
                if submission
                else "Red Team blocked this guide; fix the findings and re-run the audit."
            ),
        }

    def generate_copy(
        self,
        kind: str,
        trade: str = "",
        business_name: str = "",
        location: str = "",
        offer: str = "",
    ) -> dict[str, Any]:
        kind_key = (kind or "").strip().lower()
        if kind_key not in ("storefront_headline", "outreach"):
            raise ValueError("kind must be 'storefront_headline' or 'outreach'")
        trade_key, profile = self._profile(trade or "general")
        name = (business_name or "your business").strip()
        area = (location or "your area").strip()
        context = {
            "kind": kind_key,
            "trade": trade_key,
            "profile": profile,
            "business_name": name,
            "location": area,
            "offer": offer,
        }
        generation = "template"
        copy = self._template_copy(kind_key, name, area, profile, offer)
        if self.copy_hook is not None:
            try:
                candidate = self.copy_hook(kind_key, context)
                if candidate:
                    copy = candidate.strip()
                    generation = "llm"
                else:
                    generation = "llm_fallback_template"
            except Exception as exc:
                generation = "llm_fallback_template"
                log.warning("Copywriter LLM hook failed; using template", extra={"extra_fields": {"error": str(exc)}})
        audit = self.audit_generated_copy(copy, kind_key)
        self.cortex.remember(
            "copywriter",
            f"copy:{kind_key}:{trade_key}",
            json.dumps({"generation": generation, "passed": audit["passed"], "business_name": name}),
            "draft_created" if audit["passed"] else "red_team_failed",
        )
        return {
            "kind": kind_key,
            "trade": trade_key,
            "copy": copy,
            "generation": generation,
            "red_team": audit,
        }

    @staticmethod
    def _template_copy(kind: str, name: str, area: str, profile: dict[str, Any], offer: str) -> str:
        label = profile.get("label") or "local businesses"
        if kind == "storefront_headline":
            return f"{name} — straightforward {label} serving {area}"
        extra = f" {offer.strip()}" if offer.strip() else ""
        return (
            f"Hi {name}, I help {label} in {area} with a simple online presence and clear service pages."
            f"{extra} This is a draft for operator review, not a live send."
        )

    def audit_generated_copy(self, copy: str, kind: str) -> dict[str, Any]:
        text = (copy or "").lower()
        checks: dict[str, dict[str, Any]] = {}
        hits = [p for p in BANNED_PHRASES if p in text]
        checks["no_hype_or_income_claims"] = {
            "passed": not hits,
            "detail": "No banned phrases" if not hits else "Banned/hype phrases found: " + ", ".join(hits),
        }
        checks["non_empty"] = {
            "passed": bool((copy or "").strip()),
            "detail": "Copy is present" if (copy or "").strip() else "Copy is empty",
        }
        if kind == "outreach":
            honest = "draft" in text or "review" in text or "preview" in text
            checks["honest_draft_language"] = {
                "passed": honest,
                "detail": "Outreach copy is framed as a draft" if honest else "Outreach copy should stay draft-only",
            }
        passed = all(c["passed"] for c in checks.values())
        return {"passed": passed, "checks": checks}

    def status(self) -> dict[str, Any]:
        with self.db.session() as conn:
            mem = int(conn.execute("SELECT COUNT(*) FROM cortex_memory").fetchone()[0])
        configured = self.llm_hook is not None
        status: dict[str, Any] = {
            "module": "crew",
            "healthy": True,
            "roles": ["cortex", "strategist", "red_team", "governance"],
            "llm_hook_configured": configured,
            "strategist_mode": "llm" if configured else "template",
            "cortex_entries": mem,
        }
        if configured:
            status["llm_provider"] = self.llm_provider
            status["llm_model"] = self.llm_model
        status["crew_research_plans_count"] = self.research_plans_count()
        status["swarm_workers"] = list(SWARM_WORKER_ROLES)
        return status

    # ================================================================ swarm
    @property
    def data_dir(self) -> Path:
        """Artifact root: parent directory of the active SQLite DB file."""
        return Path(self.db.db_path).resolve().parent

    @property
    def artifacts_root(self) -> Path:
        return self.data_dir / "artifacts"

    def _swarm_llm_available(self) -> bool:
        client = self.llm_client
        return client is not None and bool(getattr(client, "configured", False)) and hasattr(client, "complete_text")

    # ------------------------------------------------ step 1: persist plan
    def create_research_plan(self, trade: str, objective: str | None = None) -> dict[str, Any]:
        trade = (trade or "").strip()
        if not trade:
            raise ValueError("trade is required")
        trade_key, profile = self._profile(trade)
        plan_id = f"plan_{uuid.uuid4().hex}"
        briefs = [json.loads(json.dumps(b)) for b in SWARM_BRIEFS]
        objective = objective or (
            f"Research and write an honest software comparison & buying guide for {profile['label']}."
        )
        now = utc_now()
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO crew_research_plans
                    (id, trade_niche, objective, briefs_json, status, guide_slug, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'planned', NULL, ?, ?)
                """,
                (plan_id, trade_key, objective, json.dumps(briefs), now, now),
            )
        self.cortex.remember("lead", f"plan:{plan_id}", json.dumps({"trade": trade_key, "workers": list(SWARM_WORKER_ROLES)}),
                            "planned")
        return self.get_research_plan(plan_id)  # type: ignore[return-value]

    def _set_plan(self, plan_id: str, status: str | None = None, guide_slug: str | None = None) -> None:
        sets, params = ["updated_at = ?"], [utc_now()]
        if status is not None:
            sets.append("status = ?")
            params.append(status)
        if guide_slug is not None:
            sets.append("guide_slug = ?")
            params.append(guide_slug)
        with self.db.session() as conn:
            conn.execute(f"UPDATE crew_research_plans SET {', '.join(sets)} WHERE id = ?", (*params, plan_id))

    @staticmethod
    def _plan_row(row: Any) -> dict[str, Any]:
        d = dict(row)
        try:
            d["briefs"] = json.loads(d.get("briefs_json") or "[]")
        except ValueError:
            d["briefs"] = []
        return d

    def get_research_plan(self, plan_id: str) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM crew_research_plans WHERE id = ?", (plan_id,)).fetchone()
            if not row:
                return None
            arts = conn.execute(
                "SELECT * FROM crew_research_artifacts WHERE plan_id = ? ORDER BY created_at, worker_role", (plan_id,)
            ).fetchall()
        plan = self._plan_row(row)
        plan["artifacts"] = [dict(a) for a in arts]
        plan["artifact_count"] = len(arts)
        return plan

    def list_research_plans(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                """
                SELECT p.*, (SELECT COUNT(*) FROM crew_research_artifacts a WHERE a.plan_id = p.id) AS artifact_count
                FROM crew_research_plans p ORDER BY p.created_at DESC, p.rowid DESC LIMIT ?
                """,
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        return [self._plan_row(r) for r in rows]

    def research_plans_count(self) -> int:
        with self.db.session() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM crew_research_plans").fetchone()[0])

    def _plan_for_guide(self, slug: str, content: str) -> str | None:
        m = PLAN_ATTR_RE.search(content or "")
        if m:
            return m.group(1).strip()
        with self.db.session() as conn:
            row = conn.execute(
                "SELECT id FROM crew_research_plans WHERE guide_slug = ? ORDER BY created_at DESC LIMIT 1", (slug,)
            ).fetchone()
        return str(row[0]) if row else None

    # ---------------------------------------------- step 2: parallel workers
    def _grounding_tokens(self, programs: list[dict[str, Any]] | None = None) -> set[str]:
        """Dollar/percentage tokens that appear in the program catalog (the only allowed numbers)."""
        toks: set[str] = set()
        for p in self.affiliate.list_programs():
            toks |= _money_tokens(" ".join(str(p.get(k, "")) for k in ("commission_summary", "name", "category")))
        return toks

    def _template_findings(
        self, role: str, trade_key: str, profile: dict[str, Any], selected: list[dict[str, Any]]
    ) -> tuple[list[dict[str, str]], str]:
        label = profile["label"]
        claims: list[dict[str, str]] = []

        def add(statement: str, category: str, source_ref: str) -> None:
            claims.append({"statement": statement, "category": category, "source_ref": source_ref})

        if role == "pricing_and_specs":
            for c in selected:
                prog = c["program"]
                name = prog["name"]
                add(
                    f"{name} is listed in the ARME program catalog under {prog['category']}; its vendor pricing "
                    "is not stored in the catalog, so confirm current plans and prices on the vendor's site.",
                    "pricing_model", f"catalog:{c['slug']}",
                )
                pros, cons = CATEGORY_PROS_CONS.get(prog["category"], GENERIC_PROS_CONS)
                add(f"{name} core platform scope ({prog['category']}): {pros}.", "core_features", f"catalog:{c['slug']}")
                add(f"{name} onboarding/setup note: {cons}.", "onboarding_setup", f"catalog:{c['slug']}")
            summary = f"Pricing-model and feature-scope notes for {len(selected)} program(s); vendor prices to be confirmed."
        elif role == "buyer_pain_points":
            for p in TRADE_PAIN_POINTS.get(trade_key, DEFAULT_PAIN_POINTS):
                add(p, "operational_bottleneck", f"trade_profile:{trade_key}")
            for crit in profile["criteria"]:
                add(f"Buyers in this trade typically evaluate: {crit}.", "buying_criteria", f"trade_profile:{trade_key}")
            for r in ADOPTION_RISKS:
                add(r, "adoption_risk", "trade_profile:general")
            summary = f"Operational bottlenecks, missed-call/scheduling friction and adoption risks for {label}."
        else:
            for c in selected:
                prog = c["program"]
                name = prog["name"]
                pros, cons = CATEGORY_PROS_CONS.get(prog["category"], GENERIC_PROS_CONS)
                add(
                    f"{name}: positioned for {prog['target_trade']}. Strength: {pros}. Tradeoff: {cons}.",
                    "trade_fit", f"catalog:{c['slug']}",
                )
                size = CATEGORY_BUSINESS_SIZE.get(prog["category"], "small businesses")
                add(f"{name} is generally best for {size}.", "best_for", f"catalog:{c['slug']}")
            summary = f"Side-by-side trade fit, strengths/tradeoffs and best-for business sizes for {label}."
        return claims, summary

    def _llm_findings(
        self, brief: dict[str, Any], trade_key: str, profile: dict[str, Any], selected: list[dict[str, Any]],
        grounded: set[str],
    ) -> tuple[list[dict[str, str]], str] | None:
        payload = {
            "brief": brief,
            "trade_key": trade_key,
            "audience": profile["label"],
            "buying_criteria": profile["criteria"],
            "trade_pain_points": TRADE_PAIN_POINTS.get(trade_key, DEFAULT_PAIN_POINTS),
            "programs": [
                {
                    "name": c["program"]["name"],
                    "slug": c["slug"],
                    "category": c["program"]["category"],
                    "good_fit_for": c["program"]["target_trade"],
                    "category_strengths": CATEGORY_PROS_CONS.get(c["program"]["category"], GENERIC_PROS_CONS)[0],
                    "category_tradeoffs": CATEGORY_PROS_CONS.get(c["program"]["category"], GENERIC_PROS_CONS)[1],
                    "source_ref": f"catalog:{c['slug']}",
                }
                for c in selected
            ],
        }
        user = (
            "Research brief and data (JSON). Cover only your brief's objective and nothing in do_not_cover.\n"
            + json.dumps(payload, indent=2)
            + "\n\nRules: use only this data; do not state any price, dollar amount, or percentage; do not invent "
            "reviews, ratings, statistics or testimonials. Return 3-8 claims."
        )
        try:
            # Serialize swarm LLM calls so parallel workers cannot race past the daily spend cap.
            with self._swarm_llm_lock:
                text = self.llm_client.complete_text(
                    SWARM_WORKER_SYSTEM_PROMPT, user, purpose=f"swarm_worker:{brief['role']}:{trade_key}"
                )
        except Exception as exc:
            log.warning("Swarm worker LLM call failed", extra={"extra_fields": {"error": str(exc)[:200]}})
            return None
        if not text:
            return None
        try:
            data = json.loads(_strip_json_fences(text))
        except ValueError:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("claims"), list):
            return None
        claims: list[dict[str, str]] = []
        for raw in data["claims"][:12]:
            if isinstance(raw, str):
                raw = {"statement": raw}
            if not isinstance(raw, dict):
                continue
            statement = " ".join(str(raw.get("statement", "")).split())[:500]
            if not statement:
                continue
            # Drop any claim carrying a dollar/percentage figure that is not in the catalog,
            # or fabricated-proof language. Never persist invented numbers.
            if _money_tokens(statement) - grounded:
                continue
            if any(p in statement.lower() for p in FABRICATED_PROOF_PHRASES):
                continue
            claims.append({
                "statement": statement,
                "category": " ".join(str(raw.get("category", brief["role"])).split())[:60] or brief["role"],
                "source_ref": " ".join(str(raw.get("source_ref", "llm:catalog")).split())[:120] or "llm:catalog",
            })
        if not claims:
            return None
        summary = " ".join(str(data.get("summary_line", "")).split())[:240]
        if not summary or (_money_tokens(summary) - grounded):
            summary = f"{brief['role'].replace('_', ' ')} findings for {profile['label']} ({len(claims)} claims)."
        return claims, summary

    def _run_worker(
        self, plan_id: str, brief: dict[str, Any], trade_key: str, profile: dict[str, Any],
        selected: list[dict[str, Any]], grounded: set[str],
    ) -> dict[str, Any]:
        role = brief["role"]
        findings = None
        if self._swarm_llm_available():
            findings = self._llm_findings(brief, trade_key, profile, selected, grounded)
            mode = "llm" if findings else "llm_fallback_template"
        else:
            mode = "template"
        if not findings:
            findings = self._template_findings(role, trade_key, profile, selected)
        claims_raw, summary = findings
        artifact_id = f"art_{uuid.uuid4().hex}"
        claims = [
            {
                "claim_id": f"{artifact_id}:{i}",
                "statement": c["statement"],
                "category": c["category"],
                "source_ref": c["source_ref"],
            }
            for i, c in enumerate(claims_raw, start=1)
        ]
        payload = {
            "artifact_id": artifact_id,
            "plan_id": plan_id,
            "worker_role": role,
            "trade_niche": trade_key,
            "brief": brief,
            "programs": [{"name": c["program"]["name"], "slug": c["slug"]} for c in selected],
            "claims": claims,
            "summary_line": summary,
            "generation_mode": mode,
            "created_at": utc_now(),
        }
        out_dir = self.artifacts_root / plan_id
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{role}.json"
        blob = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        path.write_bytes(blob)
        digest = hashlib.sha256(blob).hexdigest()
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO crew_research_artifacts
                    (id, plan_id, worker_role, file_path, sha256, generation_mode, claim_count, summary_line, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (artifact_id, plan_id, role, str(path), digest, mode, len(claims), summary, utc_now()),
            )
        # Compact handoff only: the lead never receives the raw findings in memory.
        return {
            "role": role,
            "artifact_id": artifact_id,
            "file_path": str(path),
            "summary_line": summary,
            "generation_mode": mode,
            "claim_count": len(claims),
        }

    def run_parallel_workers(
        self, plan_id: str, selected: list[dict[str, Any]] | None = None, max_programs: int = 4
    ) -> list[dict[str, Any]]:
        plan = self.get_research_plan(plan_id)
        if not plan:
            raise KeyError(f"Research plan '{plan_id}' not found")
        trade_key, profile = self._profile(plan["trade_niche"])
        if selected is None:
            if not self.affiliate.list_programs():
                self.affiliate.seed_starter_programs()
            selected = self._select_programs(profile, max_programs)
        grounded = self._grounding_tokens(selected)
        briefs = [b for b in plan["briefs"] if b.get("role") in SWARM_WORKER_ROLES]
        self._set_plan(plan_id, "researching")
        results: dict[str, dict[str, Any]] = {}
        errors: list[str] = []
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="arme-swarm") as pool:
            futures = {
                pool.submit(self._run_worker, plan_id, brief, trade_key, profile, selected, grounded): brief["role"]
                for brief in briefs
            }
            for fut, role in futures.items():
                try:
                    results[role] = fut.result()
                except Exception as exc:
                    errors.append(f"{role}: {type(exc).__name__}: {exc}")
        if errors:
            self._set_plan(plan_id, "failed")
            raise RuntimeError("Swarm worker failure: " + "; ".join(errors))
        handoffs = [results[r] for r in SWARM_WORKER_ROLES if r in results]
        self.cortex.remember(
            "lead", f"plan:{plan_id}",
            json.dumps([{"role": h["role"], "artifact_id": h["artifact_id"]} for h in handoffs]),
            "researched",
        )
        return handoffs

    # ------------------------------------ step 3: strategist reads artifacts
    def _load_artifacts(self, handoffs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        loaded = []
        for h in handoffs:
            data = json.loads(Path(h["file_path"]).read_text(encoding="utf-8"))
            data["_artifact_id"] = h["artifact_id"]
            loaded.append(data)
        return loaded

    @staticmethod
    def _research_section(plan_id: str, artifacts: list[dict[str, Any]]) -> str:
        titles = {
            "pricing_and_specs": "Pricing model & setup notes",
            "buyer_pain_points": "Common operational challenges",
            "competitive_positioning": "How the options compare for this trade",
        }
        blocks = []
        for art in artifacts:
            role = art.get("worker_role", "")
            aid = art["_artifact_id"]
            items = "".join(
                f'<li>{html.escape(c["statement"])} <small>[src:{html.escape(aid)}] '
                f'[{html.escape(c["claim_id"])}]</small></li>'
                for c in art.get("claims", [])
            )
            blocks.append(
                f'<section data-artifact="{html.escape(aid)}"><h3>{html.escape(titles.get(role, role))}</h3>'
                f"<ul>{items}</ul></section>"
            )
        return (
            f"\n    {RESEARCH_SECTION_START}\n"
            '    <div class="research-findings">\n'
            "    <h2>Research notes</h2>\n"
            "    <p>Findings below come from saved research artifacts built from the ARME program catalog and "
            "trade profiles. Confirm current pricing and features on each vendor's site.</p>\n    "
            + "\n    ".join(blocks)
            + f"\n    </div>\n    {RESEARCH_SECTION_END}\n  "
        )

    @staticmethod
    def _attach_research_metadata(
        guide_html: str, plan_id: str, artifact_ids: list[str], section: str
    ) -> str:
        ids = ",".join(artifact_ids)
        attrs = f' data-research-plan="{html.escape(plan_id, quote=True)}" data-source-artifacts="{html.escape(ids, quote=True)}"'
        m = re.search(r"<body\b([^>]*)>", guide_html, re.IGNORECASE) or re.search(r"<html\b([^>]*)>", guide_html, re.IGNORECASE)
        if m:
            guide_html = guide_html[: m.end() - 1] + attrs + guide_html[m.end() - 1:]
        else:
            guide_html = f"<div{attrs}></div>" + guide_html
        idx = guide_html.lower().rfind("</main>")
        if idx == -1:
            idx = guide_html.lower().rfind("</body>")
        if idx == -1:
            return guide_html + section
        return guide_html[:idx] + section + guide_html[idx:]

    def strategist_synthesize_from_artifacts(
        self, plan_id: str, handoffs: list[dict[str, Any]], trade: str, max_programs: int = 4
    ) -> dict[str, Any]:
        strat = self.strategist_generate(trade, max_programs)
        slug = strat["guide"]["slug"]
        artifacts = self._load_artifacts(handoffs)
        section = self._research_section(plan_id, artifacts)
        content = self._attach_research_metadata(
            str(strat["guide"]["html_content"]), plan_id, [h["artifact_id"] for h in handoffs], section
        )
        with self.db.session() as conn:
            conn.execute("UPDATE affiliate_guides SET html_content = ? WHERE slug = ?", (content, slug))
        self._set_plan(plan_id, "synthesized", guide_slug=slug)
        rationale = dict(strat["rationale"])
        rationale["research_plan_id"] = plan_id
        rationale["artifact_paths"] = [h["file_path"] for h in handoffs]
        rationale["research_claim_ids"] = [c["claim_id"] for a in artifacts for c in a.get("claims", [])]
        self.cortex.remember(
            "strategist", f"plan:{plan_id}",
            json.dumps({"guide": slug, "artifact_paths": rationale["artifact_paths"]}), "synthesized",
        )
        return {"guide": self.affiliate.get_guide(slug), "rationale": rationale, "cortex_entry": strat["cortex_entry"]}

    # ------------------------------------ step 4: citation verification
    def verify_citations(self, slug: str, content: str, plan_id: str) -> dict[str, Any]:
        issues: list[str] = []
        plan = self.get_research_plan(plan_id)
        if not plan:
            return {"passed": False, "detail": f"Research plan '{plan_id}' not found", "plan_id": plan_id}
        rows = {a["worker_role"]: a for a in plan["artifacts"]}
        root = self.artifacts_root.resolve()
        artifact_text: dict[str, str] = {}
        # (a) all 3 expected artifacts exist and match recorded SHA-256
        for role in SWARM_WORKER_ROLES:
            row = rows.get(role)
            if not row:
                issues.append(f"missing artifact record for worker '{role}'")
                continue
            path = Path(row["file_path"])
            try:
                path.resolve().relative_to(root)
            except (ValueError, OSError):
                issues.append(f"artifact for '{role}' is outside the artifacts directory")
                continue
            if not path.is_file():
                issues.append(f"artifact file missing for worker '{role}'")
                continue
            blob = path.read_bytes()
            if hashlib.sha256(blob).hexdigest() != row["sha256"]:
                issues.append(f"artifact file for worker '{role}' does not match its recorded SHA-256 (tampered)")
                continue
            artifact_text[row["id"]] = blob.decode("utf-8", errors="replace")
        known_ids = {a["id"] for a in plan["artifacts"]}

        # (b) every cited artifact ID resolves to a saved artifact of this plan
        cited: set[str] = set()
        for m in SRC_CITATION_RE.finditer(content):
            cited.add(m.group(1).strip())
        am = ARTIFACTS_ATTR_RE.search(content)
        if am:
            cited |= {x.strip() for x in am.group(1).split(",") if x.strip()}
        cited |= set(ARTIFACT_ID_RE.findall(_visible_text(content)))
        unknown = sorted(c for c in cited if c not in known_ids)
        if unknown:
            issues.append("citations to unknown artifacts: " + ", ".join(unknown[:5]))
        if not cited:
            issues.append("guide cites no research artifacts")

        # (c) ungrounded dollar/percentage claims and fabricated proof phrases
        text = _visible_text(content)
        grounded: set[str] = set()
        for t in artifact_text.values():
            try:
                data = json.loads(t)
                grounded |= _money_tokens(" ".join(c.get("statement", "") for c in data.get("claims", [])))
                grounded |= _money_tokens(str(data.get("summary_line", "")))
            except (ValueError, AttributeError):
                grounded |= _money_tokens(t)
        grounded |= self._grounding_tokens()
        ungrounded = sorted(_money_tokens(text) - grounded)
        if ungrounded:
            issues.append("ungrounded dollar/percentage claims: " + ", ".join(ungrounded[:8]))
        lower = text.lower()
        proof_hits = [
            p for p in FABRICATED_PROOF_PHRASES
            if p in lower and not any(p in t.lower() for t in artifact_text.values())
        ]
        if proof_hits:
            issues.append("fabricated proof phrases: " + ", ".join(proof_hits))

        passed = not issues
        detail = (
            f"All {len(SWARM_WORKER_ROLES)} worker artifacts verified (SHA-256), {len(cited)} cited artifact ID(s) "
            "resolved, no ungrounded numeric or proof claims"
            if passed else "; ".join(issues)
        )
        return {"passed": passed, "detail": detail, "plan_id": plan_id, "artifacts_verified": len(artifact_text)}

    # --------------------------------------------------------- swarm loop
    def run_swarm_loop(self, trade: str, max_programs: int = 4) -> dict[str, Any]:
        trade = (trade or "").strip()
        if not trade:
            raise ValueError("trade is required")
        if not self.affiliate.list_programs():
            self.affiliate.seed_starter_programs()
        _, profile = self._profile(trade)
        selected = self._select_programs(profile, max_programs)
        if not selected:
            raise ValueError("No affiliate programs available; seed the starter catalog first")
        plan = self.create_research_plan(trade)  # persisted BEFORE any worker starts
        plan_id = plan["id"]
        try:
            handoffs = self.run_parallel_workers(plan_id, selected, max_programs)
            strat = self.strategist_synthesize_from_artifacts(plan_id, handoffs, trade, max_programs)
        except Exception:
            self._set_plan(plan_id, "failed")
            raise
        slug = strat["guide"]["slug"]
        audit = self.red_team_audit(slug)
        citation = audit["checks"].get("citation_verification")
        self._set_plan(plan_id, "verified" if (citation and citation["passed"]) else "failed")
        submission = None
        if audit["passed"]:
            submission = self.submit_for_approval(slug)
        plan_after = self.get_research_plan(plan_id) or {}
        return {
            "guide": self.affiliate.get_guide(slug),
            "strategist": strat["rationale"],
            "red_team": {"passed": audit["passed"], "checks": audit["checks"]},
            "approval": submission["approval"] if submission else None,
            "next_step": (
                "Approve the publish_affiliate_guide request in the Governance queue to go live."
                if submission
                else "Red Team blocked this guide; fix the findings and re-run the audit."
            ),
            "research_plan_id": plan_id,
            "artifact_paths": [h["file_path"] for h in handoffs],
            "research_plan": {
                "plan_id": plan_id,
                "trade_niche": plan_after.get("trade_niche"),
                "objective": plan_after.get("objective"),
                "status": plan_after.get("status"),
                "guide_slug": plan_after.get("guide_slug"),
                "briefs": plan_after.get("briefs", []),
                "workers": handoffs,
            },
            "use_swarm": True,
        }


# ===================================================================== swarm
# Multi-agent research swarm (Anthropic orchestrator/worker pattern):
#   1. The lead persists a research plan (3 scoped worker briefs) BEFORE any worker runs.
#   2. 3 workers run in parallel, each seeing only its own brief + do_not_cover list.
#   3. Workers save full findings to JSON artifact files and hand back only compact paths.
#   4. Strategist synthesizes the guide by reading the artifact files.
#   5. Red Team runs a citation/claim-verification pass against the saved artifacts.
# Worker findings are grounded ONLY in the affiliate program catalog and trade profiles;
# no prices, statistics, reviews, or testimonials are ever invented.

SWARM_WORKER_ROLES = ("pricing_and_specs", "buyer_pain_points", "competitive_positioning")

SWARM_BRIEFS: list[dict[str, Any]] = [
    {
        "role": "pricing_and_specs",
        "objective": (
            "Describe each selected program's pricing model as published in the catalog (affiliate/partner terms "
            "only; vendor list prices are not in the catalog, so say they must be confirmed on the vendor's site), "
            "the onboarding/setup scope, and the core platform features of its category."
        ),
        "output_format": "JSON object {summary_line, claims:[{statement, category, source_ref}]}",
        "allowed_tools": ["program_catalog", "trade_profile"],
        "do_not_cover": ["customer pain points", "switching friction", "head-to-head winner rankings"],
    },
    {
        "role": "buyer_pain_points",
        "objective": (
            "Identify trade-specific operational bottlenecks for the target trade, missed-call and scheduling "
            "friction, and risks to team adoption of new software."
        ),
        "output_format": "JSON object {summary_line, claims:[{statement, category, source_ref}]}",
        "allowed_tools": ["trade_profile", "program_catalog"],
        "do_not_cover": ["pricing tables", "vendor feature checklists", "head-to-head winner rankings"],
    },
    {
        "role": "competitive_positioning",
        "objective": (
            "Compare the selected programs side by side for fit with the target trade, list each one's strengths "
            "and tradeoffs, and note which business sizes each is best for."
        ),
        "output_format": "JSON object {summary_line, claims:[{statement, category, source_ref}]}",
        "allowed_tools": ["program_catalog", "trade_profile"],
        "do_not_cover": ["raw pricing breakdowns", "step-by-step setup instructions", "customer pain points"],
    },
]

SWARM_WORKER_SYSTEM_PROMPT = (
    "You are one research worker in a multi-agent research team. You receive only your own brief. "
    "Use ONLY the catalog and trade data provided; never invent prices, statistics, ratings, reviews, "
    "testimonials, or customer quotes. Stay inside your brief and do not cover anything in do_not_cover. "
    "Return ONLY a JSON object with keys summary_line (string) and claims (list of objects with "
    "statement, category, source_ref). No markdown fences, no commentary."
)

# Trade-specific operational friction, phrased qualitatively (no invented numbers).
TRADE_PAIN_POINTS: dict[str, list[str]] = {
    "hvac": [
        "Calls that come in while technicians are on a job can go unanswered, and the caller may try another company.",
        "Coordinating dispatch and scheduling across multiple technicians gets harder as the team grows.",
        "Maintenance-agreement visits are easy to lose track of without recurring service tracking.",
    ],
    "plumbing": [
        "Emergency calls that arrive while a plumber is under a sink or driving between jobs can be missed.",
        "Quoting and scheduling jobs quickly matters when customers are comparing several companies.",
        "Repeat and emergency customers expect the business to remember their service history.",
    ],
    "barbershop": [
        "Calls and booking requests during a haircut are hard to answer, which can cost appointments.",
        "No-shows and forgotten appointments hurt chair time without reminders.",
        "Keeping clients rebooking depends on consistent follow-up.",
    ],
    "auto-repair": [
        "Calls that come in while staff are working on vehicles or with customers at the counter can be missed.",
        "Estimates, approvals, and invoices spread across paper and texts are hard to track.",
        "Service reminders for past customers are easy to forget without customer records.",
    ],
    "general-contractor": [
        "Calls from prospective clients during site work can go unanswered.",
        "Bids and estimates can stall without consistent follow-up through to signed jobs.",
        "Progress invoicing and job costing are hard to track across several active jobs.",
    ],
}
DEFAULT_PAIN_POINTS = [
    "Calls and inquiries that arrive while staff are busy with customers can be missed.",
    "Scheduling, quoting, and invoicing spread across separate tools creates duplicate data entry.",
    "Customer follow-up is easy to drop without a shared system.",
]
ADOPTION_RISKS = [
    "Team adoption risk: staff may keep using old habits (paper, texts, spreadsheets) unless the new tool is simple on the job.",
    "Switching friction: importing existing customers and price lists takes time, so plan the switch around a quieter period.",
]

CATEGORY_BUSINESS_SIZE: dict[str, str] = {
    "Field-service management": "solo operators up to multi-technician field teams",
    "Invoicing & accounting": "solo operators and small service businesses",
    "Accounting": "small businesses that work with an accountant",
    "POS, payments & appointments": "appointment-based and walk-in businesses",
    "CRM & marketing": "growing small businesses",
    "Sales CRM": "small sales teams and contractors tracking quotes",
    "CRM, marketing automation & agency platform": "agencies and businesses that want automation in one platform",
}

MONEY_OR_PCT_RE = re.compile(
    r"(?:\$|USD\s*|US\$\s*)\s*\d[\d,]*(?:\.\d+)?|\b\d+(?:\.\d+)?\s*(?:%|percent\b)", re.IGNORECASE
)
ARTIFACT_ID_RE = re.compile(r"\bart_[A-Za-z0-9][A-Za-z0-9_-]*")
SRC_CITATION_RE = re.compile(r"\[src:\s*([^\]\s]+)\s*\]")
PLAN_ATTR_RE = re.compile(r"data-research-plan\s*=\s*[\"']([^\"']+)[\"']")
ARTIFACTS_ATTR_RE = re.compile(r"data-source-artifacts\s*=\s*[\"']([^\"']*)[\"']")
FABRICATED_PROOF_PHRASES = [
    "customers say", "our customers", "verified review", "verified reviews", "5-star", "five-star",
    "five star", "5 star", "testimonial", "rated #", "trusted by", "studies show", "study shows",
    "research shows", "according to a survey", "survey found", "% of customers", "case study",
    "as seen on", "award-winning", "award winning",
]
RESEARCH_SECTION_START = "<!-- arme-research:start -->"
RESEARCH_SECTION_END = "<!-- arme-research:end -->"


def _norm_claim_token(tok: str) -> str:
    t = tok.lower().replace(" ", "").replace(",", "")
    t = t.replace("usd", "$", ).replace("us$", "$")
    t = t.replace("percent", "%")
    return t


def _money_tokens(text: str) -> set[str]:
    return {_norm_claim_token(m.group(0)) for m in MONEY_OR_PCT_RE.finditer(text or "")}


def _visible_text(content: str) -> str:
    t = re.sub(r"<style[\s\S]*?</style>", " ", content, flags=re.IGNORECASE)
    t = re.sub(r"<!--[\s\S]*?-->", " ", t)
    t = re.sub(r"<[^>]+>", " ", t)
    return html.unescape(t)


def _strip_json_fences(text: str) -> str:
    t = (text or "").strip()
    m = re.match(r"^\x60\x60\x60[a-zA-Z0-9_-]*\s*\n?([\s\S]*?)\n?\x60\x60\x60$", t)
    if m:
        t = m.group(1).strip()
    start, end = t.find("{"), t.rfind("}")
    if start != -1 and end > start:
        t = t[start:end + 1]
    return t

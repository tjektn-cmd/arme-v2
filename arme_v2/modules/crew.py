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

import html
import json
import re
from html.parser import HTMLParser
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

    def run_loop(self, trade: str) -> dict[str, Any]:
        """Strategist -> Red Team -> Governance (queue only; publishing needs human approval)."""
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
        return status

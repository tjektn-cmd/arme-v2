"""HighLevel affiliate offer landing page and lead capture."""

from __future__ import annotations

import html
import json
import re
from typing import Any
from urllib.parse import parse_qs, urlencode

from ..db import Database, utc_now

OFFER_SLUG = "highlevel"
MAX_BODY_BYTES = 16 * 1024
HONEYPOT_FIELD = "hp_field"
LEAD_STATUSES = ("new", "contacted", "scheduled", "completed", "archived")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
TRUE_VALUES = {"1", "true", "yes", "on", "y"}


class OfferLeadError(ValueError):
    """Raised when a claim payload is invalid (maps to HTTP 422)."""


def _clip(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _as_bool_int(value: Any) -> int:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return 1 if int(value) else 0
    return 1 if str(value or "").strip().lower() in TRUE_VALUES else 0


def parse_urlencoded(body: bytes) -> dict[str, str]:
    parsed = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
    return {key: (values[-1] if values else "") for key, values in parsed.items()}


def parse_json_object(body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise json.JSONDecodeError("Malformed JSON", getattr(exc, "doc", ""), getattr(exc, "pos", 0)) from exc
    if not isinstance(payload, dict):
        raise json.JSONDecodeError("JSON body must be an object", body.decode("utf-8", errors="replace"), 0)
    return payload


def honeypot_tripped(payload: dict[str, Any]) -> bool:
    # hp_field is the original trap; website is accepted as a second honeypot name.
    return bool(_clip(payload.get(HONEYPOT_FIELD), 500) or _clip(payload.get("website"), 500))


def validate_claim(payload: dict[str, Any]) -> dict[str, Any]:
    name = _clip(payload.get("name"), 200)
    business_name = _clip(payload.get("business_name"), 200)
    email = _clip(payload.get("email"), 320).lower()
    if not name:
        raise OfferLeadError("name is required")
    if not business_name:
        raise OfferLeadError("business_name is required")
    if not email or not EMAIL_RE.match(email):
        raise OfferLeadError("A valid email is required")
    return {
        "offer_slug": OFFER_SLUG,
        "name": name,
        "business_name": business_name,
        "trade": _clip(payload.get("trade"), 80),
        "email": email,
        "phone": _clip(payload.get("phone"), 40),
        "highlevel_signup_confirmed": _as_bool_int(payload.get("highlevel_signup_confirmed")),
        "notes": _clip(payload.get("notes"), 2000),
        "status": "new",
    }


def _page_shell(title: str, body: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)}</title>
  <style>
    :root {{ --bg:#0b1220; --card:#162033; --border:#2a3b58; --text:#f8fafc; --muted:#94a3b8; --accent:#38bdf8; --ok:#34d399; }}
    * {{ box-sizing: border-box; }}
    body {{ margin:0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: var(--bg); color: var(--text); line-height: 1.55; }}
    main {{ max-width: 720px; margin: 0 auto; padding: 1.25rem 1rem 3rem; }}
    h1 {{ font-size: 1.7rem; line-height: 1.2; margin: 0 0 0.75rem; }}
    h2 {{ font-size: 1.15rem; margin: 1.6rem 0 0.7rem; }}
    p, li {{ color: #e2e8f0; }}
    .muted {{ color: var(--muted); }}
    .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 1rem; padding: 1.1rem; margin-top: 1rem; }}
    .cta {{ display: inline-block; background: var(--accent); color: #082f49; text-decoration: none;
      font-weight: 800; padding: 0.9rem 1.1rem; border-radius: 0.7rem; min-height: 44px; }}
    .cta-row {{ display: flex; flex-wrap: wrap; gap: 0.7rem; margin: 1rem 0; }}
    ol, ul {{ padding-left: 1.2rem; }}
    label {{ display:block; font-size: 0.9rem; margin: 0.7rem 0 0.3rem; }}
    input:not([type="checkbox"]), select, textarea {{ width: 100%; background:#0b1220; color: var(--text); border: 1px solid var(--border);
      border-radius: 0.55rem; padding: 0.7rem; font-size: 1rem; }}
    label.check {{ display:flex; align-items:flex-start; gap:0.55rem; margin-top: 0.9rem; }}
    input[type="checkbox"] {{ width: 1.1rem; height: 1.1rem; margin-top: 0.2rem; flex: 0 0 auto; }}
    button {{ width: 100%; margin-top: 1rem; background: var(--ok); color: #052e16; border: 0; border-radius: 0.7rem;
      padding: 0.9rem; font-weight: 800; font-size: 1rem; min-height: 44px; }}
    .hp {{ position: absolute; left: -10000px; width: 1px; height: 1px; overflow: hidden; }}
    .disclosure {{ font-size: 0.88rem; color: var(--muted); }}
    a {{ color: var(--accent); }}
  </style>
</head>
<body>
  <main>
    {body}
  </main>
</body>
</html>"""


def _cta_href(placement: str, utm: dict[str, str] | None) -> str:
    incoming = {k: v for k, v in (utm or {}).items() if v}
    if incoming:
        params = dict(incoming)
        params.setdefault("utm_content", placement)
    else:
        params = {"utm_source": "offer-highlevel", "utm_campaign": placement}
    return html.escape(f"/go/highlevel?{urlencode(params)}", quote=True)


def landing_html(utm: dict[str, str] | None = None) -> str:
    hero_href = _cta_href("hero", utm)
    form_href = _cta_href("form", utm)
    utm_hidden = "".join(
        f'<input type="hidden" name="{html.escape(k, quote=True)}" value="{html.escape(v, quote=True)}">'
        for k, v in (utm or {}).items()
        if k in ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term") and v
    )
    body = f"""
    <p class="muted">For local trades and small-business owners</p>
    <h1>Free done-for-you missed-call text-back and online booking setup</h1>
    <p>If you run HVAC, plumbing, electrical, roofing, or a general contracting crew, missed calls often become missed jobs. Start a 14-day HighLevel trial through our tracked link, then claim a free setup of missed-call text-back and online booking.</p>
    <div class="cta-row">
      <a class="cta" href="{hero_href}" target="_blank" rel="noopener noreferrer sponsored">Start the 14-day HighLevel trial</a>
      <a class="cta" href="#claim" style="background:#1e293b;color:#f8fafc;border:1px solid #2a3b58;">Claim Your Free Setup</a>
    </div>

    <section class="card">
      <h2>How it works</h2>
      <ol>
        <li>Open the HighLevel trial through the button above. That link is tracked as <code>/go/highlevel</code>.</li>
        <li>Start the 14-day trial on HighLevel if it is a fit for your shop.</li>
        <li>Submit the claim form so we can set up missed-call text-back and online booking for you.</li>
      </ol>
    </section>

    <section class="card">
      <h2>What the free setup includes</h2>
      <ul>
        <li>Instant missed-call SMS reply</li>
        <li>2-way SMS inbox</li>
        <li>Online booking calendar link</li>
        <li>New-lead alerts</li>
      </ul>
      <p class="muted">This offer is a setup service tied to starting a HighLevel trial. It is not a guarantee of more jobs, revenue, or a specific HighLevel plan price.</p>
    </section>

    <section class="card" id="claim">
      <h2>Claim Your Free Setup</h2>
      <p class="muted">Tell us who you are. We use this only to follow up about the setup.</p>
      <form method="post" action="/offer/highlevel/claim">
        <label for="name">Your name</label>
        <input id="name" name="name" type="text" required maxlength="200" autocomplete="name">
        <label for="business_name">Business name</label>
        <input id="business_name" name="business_name" type="text" required maxlength="200" autocomplete="organization">
        <label for="trade">Trade</label>
        <select id="trade" name="trade">
          <option value="hvac">HVAC</option>
          <option value="plumbing">Plumbing</option>
          <option value="electrical">Electrical</option>
          <option value="roofing">Roofing</option>
          <option value="general-contractor">General contractor</option>
          <option value="other">Other local service</option>
        </select>
        <label for="email">Email</label>
        <input id="email" name="email" type="email" required maxlength="320" autocomplete="email">
        <label for="phone">Phone</label>
        <input id="phone" name="phone" type="tel" maxlength="40" autocomplete="tel">
        <label for="notes">Notes (optional)</label>
        <textarea id="notes" name="notes" rows="3" maxlength="2000"></textarea>
        <label class="check"><input type="checkbox" name="highlevel_signup_confirmed" value="1"> I started a HighLevel trial through the link on this page</label>
        <div class="hp" aria-hidden="true">
          <label for="hp_field">Leave this field empty</label>
          <input id="hp_field" name="hp_field" type="text" tabindex="-1" autocomplete="off">
        </div>
        {utm_hidden}
        <button type="submit">Claim Your Free Setup</button>
      </form>
    </section>

    <p class="disclosure" data-affiliate-disclosure="true">Affiliate disclosure: this page includes a tracked HighLevel affiliate link. If you start a trial or become a paying HighLevel customer through that link, we may earn a commission. HighLevel sets trial length, pricing, and product features. This page does not claim customer results or income.</p>
    <p class="cta-row"><a class="cta" href="{form_href}" target="_blank" rel="noopener noreferrer sponsored">Continue to HighLevel</a></p>
    """
    return _page_shell("Free missed-call text-back setup", body)


def render_landing_page(utm: dict[str, str] | None = None) -> str:
    return landing_html(utm)


def confirmation_html() -> str:
    body = """
    <h1>Request received</h1>
    <p>Thanks. Your free setup request is in. If you have not started the HighLevel trial yet, you can still use the tracked link below.</p>
    <p class="cta-row"><a class="cta" href="/go/highlevel" target="_blank" rel="noopener noreferrer sponsored">Start the 14-day HighLevel trial</a></p>
    <p><a href="/offer/highlevel">Back to the offer page</a></p>
    <p class="disclosure" data-affiliate-disclosure="true">Affiliate disclosure: we may earn a commission if you sign up for HighLevel through our tracked link.</p>
    """
    return _page_shell("Request received", body)


def error_html(message: str) -> str:
    body = f"""
    <h1>Could not save this request</h1>
    <p>{html.escape(message)}</p>
    <p><a href="/offer/highlevel">Return to the offer page</a></p>
    """
    return _page_shell("Could not save this request", body)


class OfferService:
    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def _row(row: Any) -> dict[str, Any]:
        data = dict(row)
        data["highlevel_signup_confirmed"] = int(data.get("highlevel_signup_confirmed") or 0)
        return data

    def create_lead(self, payload: dict[str, Any]) -> dict[str, Any]:
        fields = validate_claim(payload)
        now = utc_now()
        with self.db.session() as conn:
            cur = conn.execute(
                """
                INSERT INTO offer_leads
                    (offer_slug, name, business_name, trade, email, phone,
                     highlevel_signup_confirmed, notes, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fields["offer_slug"],
                    fields["name"],
                    fields["business_name"],
                    fields["trade"],
                    fields["email"],
                    fields["phone"],
                    fields["highlevel_signup_confirmed"],
                    fields["notes"],
                    fields["status"],
                    now,
                ),
            )
            lead_id = int(cur.lastrowid)
        lead = self.get_lead(lead_id)
        assert lead is not None
        return lead

    def get_lead(self, lead_id: int) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM offer_leads WHERE id = ?", (lead_id,)).fetchone()
            return self._row(row) if row else None

    def list_leads(self, offer_slug: str | None = None, limit: int = 200) -> dict[str, Any]:
        limit = max(1, min(int(limit), 1000))
        with self.db.session() as conn:
            if offer_slug:
                rows = conn.execute(
                    "SELECT * FROM offer_leads WHERE offer_slug = ? ORDER BY created_at DESC, id DESC LIMIT ?",
                    (offer_slug, limit),
                ).fetchall()
                count_rows = conn.execute(
                    "SELECT status, COUNT(*) AS n FROM offer_leads WHERE offer_slug = ? GROUP BY status",
                    (offer_slug,),
                ).fetchall()
                total = int(
                    conn.execute("SELECT COUNT(*) FROM offer_leads WHERE offer_slug = ?", (offer_slug,)).fetchone()[0]
                )
            else:
                rows = conn.execute(
                    "SELECT * FROM offer_leads ORDER BY created_at DESC, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
                count_rows = conn.execute(
                    "SELECT status, COUNT(*) AS n FROM offer_leads GROUP BY status"
                ).fetchall()
                total = int(conn.execute("SELECT COUNT(*) FROM offer_leads").fetchone()[0])
        counts = {status: 0 for status in LEAD_STATUSES}
        counts["total"] = total
        for row in count_rows:
            counts[str(row["status"])] = int(row["n"])
        return {"leads": [self._row(r) for r in rows], "count": total, "counts": counts}

    def update_lead(self, lead_id: int, status: str | None = None, notes: str | None = None) -> dict[str, Any]:
        lead = self.get_lead(lead_id)
        if not lead:
            raise KeyError(f"Offer lead {lead_id} not found")
        updates: dict[str, Any] = {}
        if status is not None:
            cleaned = str(status).strip().lower()
            if cleaned not in LEAD_STATUSES:
                raise OfferLeadError("status must be one of: " + ", ".join(LEAD_STATUSES))
            updates["status"] = cleaned
        if notes is not None:
            updates["notes"] = _clip(notes, 2000)
        if updates:
            sets = ", ".join(f"{key} = ?" for key in updates)
            with self.db.session() as conn:
                conn.execute(f"UPDATE offer_leads SET {sets} WHERE id = ?", (*updates.values(), lead_id))
        updated = self.get_lead(lead_id)
        assert updated is not None
        return updated

    def count(self) -> int:
        with self.db.session() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM offer_leads").fetchone()[0])

# Verified SMB & Trades Software Affiliate Programs

Niche: **small-business & trades software** (ARME v2 Affiliate module).
Verified: **Saturday, Dec 19, 2026 (PT)**. Each signup page below was fetched from the vendor's own site and returned **HTTP 200**. Commission terms are quoted from the official page (or the vendor's official program terms) as published on that date. Programs change terms often, so re-check before relying on a rate.

> **No referral IDs are stored anywhere in ARME v2.** Every starter link is seeded as a draft with
> `destination_url = "unconfigured"` and `is_configured = 0`. `/go/{slug}` refuses unconfigured links (HTTP 400),
> and Red Team blocks any guide that links to an unconfigured slug, until Thomas pastes his own approved
> affiliate URL via the Live Console or `PATCH /api/affiliate/links/{slug}`.

| # | Program | Official signup URL (HTTP 200) | Published commission terms | Target trade | Tracked slug |
|---|---------|-------------------------------|----------------------------|--------------|--------------|
| 1 | **Jobber** | https://www.getjobber.com/affiliates/ | Affiliate page says "industry-leading commission" without a number. Jobber's official [Partner Program Terms](https://www.getjobber.com/partner-program-terms-conditions/) state a referral fee of **20% of subscription fees collected for the first 12 months**, with a **90-day** tracking cookie (unless the Program Dashboard sets different terms). | HVAC, plumbing, landscaping, cleaning & other home-service pros | `jobber` |
| 2 | **Housecall Pro** | https://www.housecallpro.com/paid-affiliates/ | "**Earn up to $250 per customer based on industry**"; paid for each qualified lead generated and more when the lead enrolls (PartnerStack). US & Canada leads only. | HVAC, plumbing, electrical, garage, landscaping, general contractor, handyman, automotive | `housecall-pro` |
| 3 | **FreshBooks** | https://www.freshbooks.com/affiliate-program | "**Earn up to $200 per sale**"; paid for trial sign-ups and upgrades to paid plans (PartnerStack). Requires original content; coupon, ad-only, social-only or email-only publishers are declined. | Service-based small businesses, contractors, freelancers | `freshbooks` |
| 4 | **QuickBooks Online (Intuit Product Referrals)** | https://quickbooks.intuit.com/partners/qbbusinessaffiliates/ | "Partners earn a **one-time payout ranging from $25 to $300** per eligible subscription, depending on the QuickBooks plan"; credited after the customer stays active 60 days. Requires US EIN, US address and US bank account. | Small businesses & trades needing bookkeeping | `quickbooks` |
| 5 | **Square** | https://squareup.com/us/en/affiliate | Commission "on activations and select sales" across eligible Square products via the Impact network; **exact rate shown after partner signup** (not published on the page). 30-day cookie; $50 minimum payout. | Barbershops, salons, auto shops, retail & service businesses | `square` |
| 6 | **HubSpot** | https://www.hubspot.com/partners/affiliates | "**30% recurring commission** for up to one year" and a **180-day** cookie window. | Growing small businesses & service companies (CRM/marketing) | `hubspot` |
| 7 | **Pipedrive** | https://www.pipedrive.com/en/affiliate-partnership | "**20% revenue share for the first 12 months** of a new paying customer" (Rising tier); 30% at Growth tier; **90-day** cookie (PartnerStack). | Contractors & small teams tracking quotes/jobs (sales CRM) | `pipedrive` |
| 8 | **HighLevel (GoHighLevel)** | https://www.gohighlevel.com/affiliates (redirects to the official join page) | "**40% recurring commissions**"; the official [Affiliate Program Agreement](https://www.gohighlevel.com/affiliate-policy) lists 40% on direct referrals (5% second-tier), last-click 90-day window, and the customer must stay in good standing 45 days. | Marketing agencies serving local businesses; local service businesses | `highlevel` |

## Checked but not included

| Program | Result |
|---------|--------|
| Calendly | https://calendly.com/affiliates returns 200 but says "**No openings at the moment.**" Not active. |
| GlossGenius | Only an in-app customer referral program ($30 subscription credit each), not a publisher affiliate program. |
| Vagaro | Only a customer "Refer a Friend" program found on official pages; no official publisher affiliate signup page verified. |
| Wave | https://www.waveapps.com/affiliate-program returned 404; no official program page verified. |

## How the crew uses these

- **Strategist** ranks programs by trade fit: HVAC/plumbing lean on field-service + invoicing/accounting; barbershops lean on booking/POS + CRM; auto-repair and general contractors mix POS/field-service, CRM and accounting.
- **Red Team** requires the FTC affiliate disclosure banner, no hype or income claims, only configured internal `/go/{slug}` links, and safe HTML.
- **Governance**: a Red-Team-passed guide is queued as `publish_affiliate_guide`; it is public at `/guides/{slug}` only after Thomas approves it.

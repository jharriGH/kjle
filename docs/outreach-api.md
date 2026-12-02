# KJLE Outreach API v1 — Dossier / Findings / Signals

Base URL: `https://kjle-api.onrender.com/kjle/v1`  (spec shorthand `/v1/outreach/...` = `/kjle/v1/outreach/...`)

KJLE already scores pain and enriches leads. This API **exposes** that data; it does not rescore or re-enrich.

## Auth

Same scheme as Outreach Contract v1 (`api/routes/outreach_contract.py::_outreach_auth`):

```
Authorization: Bearer <KJLE API key>
X-KJE-Service: outreachenginez          # caller slug, required
```

- OE lane key: the active per-consumer `api_keys` row labelled **`outreachenginez`** (scope read,write,contacts:read). The raw value lives in the Brain vault, never in this repo.
- `OUTREACH_API_KEY` (master, Render env var) is also accepted.
- Errors: `{"detail": {"error": {"code", "message", "retryable"}}}`. `401` unauthorized, `400` bad_request/invalid_cursor, `422` schema validation, `503` db_error (retryable).
- Write endpoints honour `Idempotency-Key` (replayed 7 days) where noted.

---

## 1. GET /outreach/leads — dossiers

Active leads only; `do_not_contact = true` is always excluded. Ordered by `pain_score DESC` (nulls last), then `id`.

| Param | Type | Notes |
|---|---|---|
| `niche` | csv | `niche_slug` values |
| `category` | str | substring match on `category` |
| `state` | csv | 2-letter codes |
| `city` | str | case-insensitive match |
| `lat`,`lng`,`radius_miles` | float | all three together; bounding box + exact haversine post-filter (a page may hold fewer than `limit` rows; keep paging on `next_cursor`). Adds `distance_miles` |
| `min_pain_score` | float | `leads.pain_score >=` |
| `min_pain_website` / `_reputation` / `_seo` / `_social` / `_bizintel` | float | sub-score minimums |
| `has_website`, `has_email`, `has_social` | bool | `has_social` = any of facebook/instagram/linkedin/twitter URL |
| `exclude_contacted_days` | int | drop leads with `last_contacted_at` within N days |
| `ids` | csv UUIDs | fetch specific dossiers (max 100); e.g. for a signal's `lead_id` |
| `limit` | int | 1–100, default 25 |
| `cursor` | str | opaque `next_cursor` from previous page |

```
GET /kjle/v1/outreach/leads?niche=roofing&state=CA&min_pain_score=30&has_email=true&exclude_contacted_days=30&limit=2
```

```json
{
  "leads": [{
    "kjle_lead_id": "3f0c9c0e-6a57-4c0e-9d57-2f1d8f7c1a11",
    "identity": {"business_name": "Acme Roofing", "owner_name": "Dana Cruz", "category": "Roofing contractor",
      "niche_slug": "roofing", "address": "12 Main St", "city": "Long Beach", "state": "CA", "zip": "90802",
      "lat": 33.77, "lng": -118.19, "tz": "America/Los_Angeles", "website": "https://acme-roofing.com",
      "business_key": "acme-roofing.com", "source": "outscraper"},
    "contact": {"email": "info@acme-roofing.com", "email_status": "valid", "email_valid": true,
      "email_trust": "high", "email_provider": "google_workspace",
      "page_emails": ["sales@acme-roofing.com"], "phones": ["+15625551212", "+15625559999"],
      "whatsapp": null, "contact_form_url": "https://acme-roofing.com/contact", "form_status": "has_form",
      "form_target_email": null, "do_not_contact": false},
    "socials": {"facebook_url": "https://facebook.com/acme", "instagram_url": null, "instagram_followers": null,
      "linkedin_url": null, "twitter_url": null, "outreach_socials": null},
    "site": {"has_website": true, "reachable": true, "dead": false, "parked": false, "ssl": false,
      "mobile_friendly": false, "pagespeed_mobile": 31, "pagespeed_desktop": 58, "has_chat_widget": false,
      "chat_provider": null, "outdated_tech": true, "copyright_year": 2019, "platform": "wordpress",
      "has_booking": false, "has_contact_form": true, "accessibility_score": 52.0, "accessibility_violations": 14,
      "accessibility_critical": 3, "ad_pixels": {"facebook": false, "google": false, "google_analytics": true, "adwords": false},
      "domain_expired": false, "domain_expiring_soon": false},
    "reviews": {"google_stars": 3.6, "google_review_count": 9, "google_profile_claimed": true,
      "yelp_stars": null, "yelp_review_count": null, "facebook_stars": null, "facebook_review_count": null},
    "pain": {"pain_score": 61.0, "website": 40.0, "reputation": 15.0, "seo": 3.0, "social": 3.0, "bizintel": 0.0,
      "version": 3, "computed_at": "2026-11-30T04:12:09+00:00",
      "top_pains": [
        {"dimension": "website", "reason": "No SSL certificate (browsers flag the site as Not Secure)", "dimension_score": 40.0},
        {"dimension": "website", "reason": "Site is not mobile friendly", "dimension_score": 40.0},
        {"dimension": "website", "reason": "Slow on mobile (PageSpeed 31/100)", "dimension_score": 40.0},
        {"dimension": "website", "reason": "Outdated website technology", "dimension_score": 40.0},
        {"dimension": "website", "reason": "Stale site (copyright 2019)", "dimension_score": 40.0}]},
    "outreach": {"last_contacted_at": null, "contact_count": 0, "last_campaign_attached_at": null},
    "findings": {"contact_form_url": {"value": "https://acme-roofing.com/contact", "source": "contactenginez", "seen_at": "2026-12-02T18:00:00+00:00"}},
    "distance_miles": null
  }],
  "count": 1,
  "next_cursor": "NjF8M2YwYzljMGUtNmE1Ny00YzBlLTlkNTctMmYxZDhmN2MxYTEx",
  "as_of": "2026-12-02T21:30:00+00:00"
}
```

Notes
- `top_pains` is derived from the existing sub-scores/facts (dimensions ordered by sub-score, max 5). A fact that is unknown (null) never produces a pain.
- `site.has_chat_widget` = `website_has_chat_widget`, falling back to `has_chatbot` (the populated column today).
- `contact.phones` merges `phone`, `outscraper_phone` and `extra_phones` findings. `contact.page_emails`, `whatsapp`, `contact_form_url`, `form_target_email` come from findings (latest per field).
- `next_cursor` is `null` on the last page.

---

## 2. POST /outreach/findings — gap-field write-back

For ContactEnginez / ScanEnginez. Allowed `field`s: `contact_form_url`, `form_status`, `form_target_email`, `page_emails`, `whatsapp`, `extra_phones`, `site_dead`.

Every accepted finding is appended to `outreach_findings (lead_id, field, value, source, seen_at)`. Only `form_status` and `site_dead` have a `leads` column; those are written **only when the lead's column is currently NULL** (never overwritten). Setting `site_dead=true` also raises a `site_dead` signal.

Value types: `site_dead` bool · `page_emails`/`extra_phones` non-empty list of strings (≤50; emails must contain `@`) · `contact_form_url` http(s) URL · `form_target_email` email · `form_status`/`whatsapp` non-empty string. Max 500 findings per request. `source` defaults to the `X-KJE-Service` header; `seen_at` defaults to now. Supports `Idempotency-Key`.

```json
POST /kjle/v1/outreach/findings
{"findings": [
  {"lead_id": "3f0c9c0e-6a57-4c0e-9d57-2f1d8f7c1a11", "field": "contact_form_url", "value": "https://acme-roofing.com/contact", "source": "contactenginez"},
  {"lead_id": "3f0c9c0e-6a57-4c0e-9d57-2f1d8f7c1a11", "field": "page_emails", "value": ["sales@acme-roofing.com"]},
  {"lead_id": "3f0c9c0e-6a57-4c0e-9d57-2f1d8f7c1a11", "field": "site_dead", "value": false}
]}
```
```json
{"status": "ok", "accepted": 3, "rejected": [], "leads_updated": 1, "as_of": "2026-12-02T21:31:00+00:00"}
```
Per-item failures are returned in `rejected` as `{index, lead_id, reason}` (e.g. `unknown lead_id`, `site_dead must be boolean`); valid items in the same request still land.

---

## 3. Signals

`outreach_signals (id, lead_id, type, detail, detected_at, consumed_at)`. Poll-based.

| `type` | Raised when | `detail` |
|---|---|---|
| `pain_score_change` | DB trigger: active lead's `pain_score` moves by >= 10 on any recompute | `{old, new, delta}` |
| `chat_widget_flip` | `website_has_chat_widget` or `has_chatbot` flips true<->false (both known) | `{column, has_chat_widget, provider}` |
| `site_dead` | `site_dead` becomes true | `{website}` |
| `signal_permit` / `signal_violation` / `signal_funded` / `signal_formd` | new row in `permit_leads` / `violation_leads` / `funded_leads` / `formd_leads` (imported after 2026-12-02) matches an active lead by exact email or website host | `{source_table, source_row_id, row}` (row minus `raw_data`) |

Table-signal linking runs inside `GET /outreach/signals` (throttled to once per 5 min via `outreach_scan_table_signals()`); it is idempotent (`dedupe_key`). Historic rows are not back-filled.

### GET /outreach/signals

| Param | Notes |
|---|---|
| `since` | ISO-8601, `detected_at >=` |
| `unconsumed` | `true` = only not yet acked (default false) |
| `type` | csv of types |
| `lead_id` | one lead |
| `after_id` | cursor: ids greater than this |
| `limit` | 1–500, default 100 |

```
GET /kjle/v1/outreach/signals?since=2026-12-02T00:00:00Z&unconsumed=true&limit=100
```
```json
{"signals": [
  {"id": 101, "lead_id": "3f0c9c0e-6a57-4c0e-9d57-2f1d8f7c1a11", "type": "pain_score_change",
   "detail": {"old": 40, "new": 55, "delta": 15}, "detected_at": "2026-12-02T20:10:00+00:00", "consumed_at": null}],
 "count": 1, "next_cursor": null, "as_of": "2026-12-02T21:32:00+00:00"}
```
`next_cursor` (a signal id) is non-null when the page was full; pass it back as `after_id`.

### POST /outreach/signals/ack
```json
POST /kjle/v1/outreach/signals/ack
{"ids": [101, 102]}
```
```json
{"status": "ok", "acked": 2, "requested": 2, "as_of": "2026-12-02T21:33:00+00:00"}
```
Idempotent: already-consumed signals are not re-stamped and not counted.

Recommended OE loop: `GET signals?unconsumed=true` → `GET leads?ids=<lead_ids>` for dossiers → act → `POST signals/ack`.

---

## Related existing endpoints (unchanged)
`POST /outreach/leads/search`, `POST /outreach/leads/count`, `POST /dnc/check`, `POST /dnc`, `POST /outreach/signals` (ContactEnginez signal write-back; note this is a *POST* on the same path as the new GET list), tz-backfill admin.

## Storage / migration
`migrations/2026_12_02_outreach_api.sql` — tables `outreach_findings`, `outreach_signals`, `outreach_signal_state`; trigger `trg_outreach_leads_signals` on `leads` (WHEN-guarded, fires only when pain_score / chat flags / site_dead change); function `outreach_scan_table_signals()`. Idempotent; additive.

"""
KJLE — Prompt 27: CSV Management
Route prefix handled in main.py: /kjle/v1
"""

import base64
import csv
import gzip
import hashlib
import json
import io
import logging
import os
import re
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel

from ..database import get_db

logger = logging.getLogger(__name__)

router = APIRouter()

# ── Shared upload store (Supabase table: csv_uploads) ─────────────────────────
# Uploads are persisted to Supabase rather than process memory so that ANY API
# worker can retrieve them at /csv/import time. A prior in-memory dict broke
# under multi-worker deployments (Render Standard): the upload landed in one
# worker's memory and the follow-up import request load-balanced to a different
# worker, yielding 404 "not found or expired". The shared table is immune to
# that and self-cleans (rows are deleted on import + purged after the TTL).

_UPLOAD_TTL_SECONDS = 3600  # uploads unused for >1h are considered expired

MAX_FILE_SIZE = 50 * 1024 * 1024  # 50MB
# Staged payload is gzip+base64'd and split across rows of at most this many
# chars so no single PostgREST request body gets large.
_STAGE_CHUNK_CHARS = 1_000_000
PREVIEW_ROWS = 5

# ── Known lead fields ─────────────────────────────────────────────────────────

LEAD_FIELDS = [
    "business_name", "phone", "email", "website",
    "address", "city", "state", "zip",
    "niche_slug", "pain_score", "notes",
    "owner_name", "google_stars", "google_review_count",
    "yelp_url",
]

FIELD_ALIASES: Dict[str, List[str]] = {
    "business_name":       ["business", "company", "name", "biz_name", "business name"],
    "phone":               ["phone", "phone_number", "tel", "telephone", "mobile", "cell"],
    "email":               ["email", "email_address", "e-mail"],
    "website":             ["website", "url", "web", "site", "domain"],
    "city":                ["city", "town", "municipality"],
    "state":               ["state", "province", "region", "st"],
    "zip":                 ["zip", "zipcode", "zip_code", "postal", "postal_code"],
    "niche_slug":          ["niche", "category", "type", "industry", "vertical", "niche_slug"],
    "pain_score":          ["pain", "pain_score", "score", "priority"],
    "owner_name":          ["owner", "owner_name", "contact", "contact_name"],
    "yelp_url":            ["yelp", "yelp_url", "yelp_link", "yelp_profile"],
    "google_stars":        ["stars", "rating", "google_stars", "google_rating"],
    "google_review_count": ["reviews", "review_count", "google_reviews"],
}


# ── Pydantic models ───────────────────────────────────────────────────────────

class ImportOptions(BaseModel):
    field_mapping: Dict[str, str]                  # csv_column -> lead_field
    niche_slug_override: Optional[str] = None
    normalize_niche: bool = True
    skip_duplicates: bool = True
    default_pain_score: Optional[int] = None
    state_override: Optional[str] = None


# ── Helpers ───────────────────────────────────────────────────────────────────

def _purge_expired_uploads(db) -> None:
    """Best-effort cleanup of stale upload rows (older than the TTL)."""
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=_UPLOAD_TTL_SECONDS)).isoformat()
        db.table("csv_uploads").delete().lt("created_at", cutoff).execute()
    except Exception as e:
        logger.warning(f"[csv-import] Could not purge expired uploads: {e}")


def _chunk_id(upload_id: str, i: int) -> str:
    # csv_uploads.upload_id is a uuid column: derive deterministic child uuids
    return upload_id if i == 0 else str(uuid.uuid5(uuid.UUID(upload_id), str(i)))


def _store_upload(db, upload_id: str, data: dict) -> None:
    """Persist an upload to the shared Supabase store so any worker can read it.

    The payload is JSON -> gzip -> base64, split into <=1MB-char chunks stored
    as separate csv_uploads rows (chunk 0 keeps the bare upload_id and carries
    the chunk count; others use a uuid5 derived from upload_id + n). Legacy uncompressed rows
    (payload dict with "rows") are still read by _fetch_upload.
    """
    _purge_expired_uploads(db)
    blob = base64.b64encode(
        gzip.compress(json.dumps(data, separators=(",", ":")).encode("utf-8"), 6)
    ).decode("ascii")
    parts = [blob[i:i + _STAGE_CHUNK_CHARS] for i in range(0, len(blob), _STAGE_CHUNK_CHARS)] or [""]
    now = datetime.now(timezone.utc).isoformat()
    written = []
    try:
        # write extra chunks first, head row last (head presence == complete)
        for i in range(len(parts) - 1, -1, -1):
            payload = {"_gz": 1, "n": len(parts), "i": i, "data": parts[i]}
            db.table("csv_uploads").insert({
                "upload_id": _chunk_id(upload_id, i), "payload": payload, "created_at": now,
            }).execute()
            written.append(_chunk_id(upload_id, i))
    except Exception:
        try:
            db.table("csv_uploads").delete().in_("upload_id", written).execute()
        except Exception:
            pass
        raise


def _fetch_upload(db, upload_id: str) -> Optional[dict]:
    """Retrieve a previously stored upload payload, or None if missing/expired."""
    res = (
        db.table("csv_uploads")
        .select("payload")
        .eq("upload_id", upload_id)
        .execute()
    )
    if not res.data:
        return None
    head = res.data[0].get("payload")
    if not (isinstance(head, dict) and head.get("_gz")):
        return head  # legacy uncompressed row
    n = int(head.get("n", 1))
    parts = {0: head.get("data", "")}
    if n > 1:
        ids = [_chunk_id(upload_id, i) for i in range(1, n)]
        r2 = db.table("csv_uploads").select("upload_id,payload").in_("upload_id", ids).execute()
        for row in (r2.data or []):
            pl = row.get("payload") or {}
            parts[int(pl.get("i", 0))] = pl.get("data", "")
        if len(parts) != n:
            return None  # partially purged/expired
    blob = "".join(parts[i] for i in range(n))
    return json.loads(gzip.decompress(base64.b64decode(blob)).decode("utf-8"))


def _delete_upload(db, upload_id: str) -> bool:
    """Remove an upload (all chunk rows) from the shared store. True if a row existed."""
    n = 1
    try:
        head = db.table("csv_uploads").select("payload").eq("upload_id", upload_id).execute()
        pl = head.data[0].get("payload") if head.data else None
        if isinstance(pl, dict) and pl.get("_gz"):
            n = int(pl.get("n", 1))
    except Exception as e:
        logger.warning(f"[csv-import] could not read chunk count for {upload_id}: {e}")
    if n > 1:
        try:
            db.table("csv_uploads").delete().in_(
                "upload_id", [_chunk_id(upload_id, i) for i in range(1, n)]
            ).execute()
        except Exception as e:
            logger.warning(f"[csv-import] chunk cleanup failed for {upload_id}: {e}")
    res = db.table("csv_uploads").delete().eq("upload_id", upload_id).execute()
    return bool(res.data)


def _suggest_mappings(headers: List[str]) -> Dict[str, str]:
    """Fuzzy-match CSV headers to known lead fields via FIELD_ALIASES."""
    suggestions: Dict[str, str] = {}
    for csv_col in headers:
        normalized = csv_col.strip().lower().replace(" ", "_").replace("-", "_")
        # Direct match first
        if normalized in LEAD_FIELDS:
            suggestions[csv_col] = normalized
            continue
        # Alias match
        for lead_field, aliases in FIELD_ALIASES.items():
            if normalized in [a.replace(" ", "_").replace("-", "_") for a in aliases]:
                suggestions[csv_col] = lead_field
                break
    return suggestions


def _normalize_niche(raw: str) -> str:
    return raw.strip().lower().replace(" ", "_").replace("-", "_")


def _clean_phone(raw: str) -> Optional[str]:
    digits = re.sub(r"\D", "", raw or "")
    return digits if len(digits) >= 10 else None


def _valid_email(raw: str) -> bool:
    return "@" in (raw or "") and "." in (raw or "").split("@")[-1]


_FREE_DOMAINS: frozenset = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "rocketmail.com",
    "hotmail.com", "hotmail.co.uk", "hotmail.fr", "hotmail.de", "hotmail.es",
    "outlook.com", "outlook.co.uk", "live.com", "live.co.uk", "live.ca",
    "live.fr", "live.de", "msn.com", "aol.com", "icloud.com", "me.com",
    "comcast.net", "verizon.net", "sbcglobal.net", "att.net",
    "yahoo.co.uk", "yahoo.fr", "yahoo.de", "yahoo.es", "yahoo.it",
    "yahoo.com.au", "yahoo.ca", "protonmail.com", "protonmail.ch", "pm.me",
})


def _domain_to_name(domain: str) -> Optional[str]:
    """Strip www, drop TLD, replace separators with spaces, Title Case."""
    domain = domain.lower().strip()
    if domain.startswith("www."):
        domain = domain[4:]
    base = domain.rsplit(".", 1)[0]
    name = re.sub(r"[-_.]", " ", base).strip()
    return name.title() if name else None


def _derive_business_name(website: Optional[str], email: Optional[str]) -> Optional[str]:
    """
    Derive a business_name from website or email when the source is blank.
    Priority: (a) website domain  (b) email domain if not freemail
              (c) email local-part  (d) None → caller skips the row.
    """
    if website:
        m = re.search(r"https?://([^/?#:]+)", website)
        raw_host = m.group(1) if m else website
        name = _domain_to_name(raw_host)
        if name:
            return name

    if email and "@" in email:
        domain = email.split("@", 1)[1].lower().strip()
        if domain not in _FREE_DOMAINS:
            name = _domain_to_name(domain)
            if name:
                return name
        local = re.sub(r"[-_.]", " ", email.split("@", 1)[0]).strip()
        if local:
            return local.title()

    return None


def _compute_fingerprint(phone: str, business_name: str) -> Optional[str]:
    """Canonical fingerprint: sha256(phone10:normname)[:32]. Returns None if no valid 10-digit phone."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11 and digits.startswith("1"):
        phone10 = digits[-10:]
    elif len(digits) == 10:
        phone10 = digits
    else:
        return None
    normname = re.sub(r"[^a-z0-9]", "", (business_name or "").lower())
    return hashlib.sha256(f"{phone10}:{normname}".encode()).hexdigest()[:32]


_FILL_FIELDS = ("email", "website", "address", "city", "state", "zip",
                "facebook_url", "instagram_url", "linkedin_url")


def _blank(v) -> bool:
    return v is None or (isinstance(v, str) and v.strip() == "")


def _fill_blank_fields(db, candidates: Dict[str, dict]) -> int:
    """ON CONFLICT (fingerprint) the insert is DO NOTHING, so a lead first ingested
    without an email never gains one. For fingerprints that already exist, fill
    email (and other blank fields) from the incoming row. Never overwrites a
    non-empty value. Returns number of leads that gained an email."""
    filled = 0
    fps = list(candidates)
    for i in range(0, len(fps), 200):
        sub = fps[i:i + 200]
        try:
            res = (db.table("leads").select("id,fingerprint," + ",".join(_FILL_FIELDS))
                   .in_("fingerprint", sub).execute())
        except Exception as e:
            logger.warning(f"[csv-import] fill-on-conflict select failed: {e}")
            continue
        for ex in (res.data or []):
            inc = candidates.get(ex.get("fingerprint"))
            if not inc or not ex.get("id"):
                continue
            patch = {f: inc[f] for f in _FILL_FIELDS
                     if not _blank(inc.get(f)) and _blank(ex.get(f))}
            if not patch:
                continue
            if "email" in patch:
                patch["contactable"] = True
            # stage-entry marker: the pipeline-integrity watchdog measures staleness from
            # updated_at, so a just-backfilled old lead is not flagged as stalled.
            patch["updated_at"] = datetime.now(timezone.utc).isoformat()
            try:
                q = db.table("leads").update(patch).eq("id", ex["id"])
                if "email" in patch:
                    # race guard: only if still blank
                    q = q.or_("email.is.null,email.eq.")
                r = q.execute()
                if "email" in patch and r.data:
                    filled += 1
            except Exception as e:
                logger.warning(f"[csv-import] fill-on-conflict update failed for {ex['id']}: {e}")
    return filled


def _parse_csv_bytes(content: bytes) -> tuple[List[str], List[dict]]:
    """Return (headers, rows_as_dicts)."""
    text = content.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    headers = list(reader.fieldnames or [])
    rows = [dict(row) for row in reader]
    return headers, rows


# ── POST /csv/upload ──────────────────────────────────────────────────────────

@router.post("/csv/upload")
async def upload_csv(file: UploadFile = File(...), db=Depends(get_db)):
    """Upload a CSV file, preview first 5 rows, return suggested field mappings."""

    if os.getenv("CSV_INGEST_ENABLED", "true").lower() in {"false", "0", "no", "off"}:
        logger.info("csv ingest paused via CSV_INGEST_ENABLED")
        return {"status": "ingestion_paused", "rows_processed": 0}

    if not file.filename or not file.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="Only .csv files are accepted.")

    content = await file.read()

    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail="File exceeds 50MB limit.")

    if not content.strip():
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    try:
        headers, rows = _parse_csv_bytes(content)
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"Could not parse CSV: {e}")

    if not headers:
        raise HTTPException(status_code=422, detail="CSV has no headers.")

    upload_id = str(uuid.uuid4())
    preview = rows[:PREVIEW_ROWS]
    suggested = _suggest_mappings(headers)

    try:
        _store_upload(db, upload_id, {
            "filename": file.filename,
            "headers": headers,
            "rows": rows,
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
        })
    except Exception as e:
        logger.warning(f"[csv-import] csv_uploads insert failed — upload not stored: {e}")
        raise HTTPException(status_code=503, detail="upload_store_unavailable: could not persist upload session")

    return {
        "upload_id": upload_id,
        "filename": file.filename,
        "row_count": len(rows),
        "headers": headers,
        "preview": preview,
        "suggested_mappings": suggested,
    }


# ── POST /csv/import/{upload_id} ─────────────────────────────────────────────

@router.post("/csv/import/{upload_id}")
async def import_csv(upload_id: str, opts: ImportOptions, db=Depends(get_db)):
    """Import leads from a previously uploaded CSV using caller-supplied field mapping."""

    upload = _fetch_upload(db, upload_id)
    if not upload:
        raise HTTPException(
            status_code=404,
            detail=f"Upload ID '{upload_id}' not found or expired. Re-upload the file.",
        )

    rows: List[dict] = upload["rows"]
    filename: str = upload["filename"]
    mapping: Dict[str, str] = opts.field_mapping  # csv_col -> lead_field

    imported = 0
    skipped_duplicate = 0
    skipped_invalid = 0
    failed = 0
    failed_rows: List[dict] = []

    # Dedup prefetch — TARGETED: only pull the existing phones that actually
    # collide with THIS chunk (scales with chunk size, not the whole leads table).
    # The prior version paginated all ~600K phones on every chunk import, which
    # made each chunk take minutes. Here we clean the chunk's phones first (same
    # logic as the per-row pass below) and fetch matches with a single IN query.
    existing_phones: set = set()
    existing_fingerprints: set = set()
    if opts.skip_duplicates:
        phone_cols = [c for c, f in mapping.items() if f == "phone"]
        chunk_phones: set = set()
        for row in rows:
            for c in phone_cols:
                cp = _clean_phone(row.get(c, ""))
                if cp:
                    chunk_phones.add(cp)
        if chunk_phones:
            try:
                # Chunk the IN list to keep query strings well within limits.
                phone_list = list(chunk_phones)
                for i in range(0, len(phone_list), 500):
                    sub = phone_list[i:i + 500]
                    res = (
                        db.table("leads")
                        .select("phone")
                        .in_("phone", sub)
                        .execute()
                    )
                    for r in (res.data or []):
                        if r.get("phone"):
                            existing_phones.add(re.sub(r"\D", "", r["phone"]))
            except Exception as e:
                logger.warning(f"[csv-import] Could not fetch existing phones for dedup: {e}")

        # Fingerprint prefetch — mirrors the phone prefetch above.
        bname_cols = [c for c, f in mapping.items() if f == "business_name"]
        chunk_fps: set = set()
        for row in rows:
            raw_ph = next((row.get(c, "") or "" for c in phone_cols), "")
            raw_bn = next((row.get(c, "") or "" for c in bname_cols), "")
            fp = _compute_fingerprint(raw_ph, raw_bn)
            if fp:
                chunk_fps.add(fp)
        if chunk_fps:
            try:
                fp_list = list(chunk_fps)
                for i in range(0, len(fp_list), 500):
                    sub = fp_list[i:i + 500]
                    res = (
                        db.table("leads")
                        .select("fingerprint")
                        .in_("fingerprint", sub)
                        .execute()
                    )
                    for r in (res.data or []):
                        if r.get("fingerprint"):
                            existing_fingerprints.add(r["fingerprint"])
            except Exception as e:
                logger.warning(f"[csv-import] Could not fetch existing fingerprints for dedup: {e}")

    to_insert: List[tuple] = []  # (row_num, lead) queued for bulk insert
    fill_candidates: Dict[str, dict] = {}  # fingerprint -> incoming lead (valid email) for fill-on-conflict
    email_filled = 0
    dbg = {"raw_email": 0, "after_mapping": 0, "after_valid_email": 0,
           "queued_with_email": 0, "inserted_with_email": 0}
    email_cols = [c for c, f in mapping.items() if f == "email"]
    for idx, row in enumerate(rows):
        row_num = idx + 1
        try:
            lead: Dict[str, Any] = {}
            if any(str(row.get(c) or "").strip() for c in email_cols):
                dbg["raw_email"] += 1

            # Map CSV columns -> lead fields
            # An absent or empty mapped column must never overwrite a value
            # already set by an earlier column (e.g. "email" and "Email Address"
            # both -> email; only "email" exists in the file).
            for csv_col, lead_field in mapping.items():
                if csv_col not in row:
                    continue
                raw_val = row.get(csv_col)
                if raw_val is None:
                    continue
                sval = str(raw_val).strip()
                if sval == "":
                    continue
                lead[lead_field] = sval

            if lead.get("email"):
                dbg["after_mapping"] += 1

            # ── phone validation ──────────────────────────────────────────
            raw_phone = lead.get("phone", "")
            clean_phone = _clean_phone(raw_phone)
            if not clean_phone:
                skipped_invalid += 1
                failed_rows.append({"row": row_num, "data": row, "reason": "Invalid or missing phone"})
                continue
            lead["phone"] = clean_phone

            # ── fingerprint ───────────────────────────────────────────────
            fp = _compute_fingerprint(clean_phone, lead.get("business_name", ""))

            # ── email validation (soft — skip field if invalid) ───────────
            if "email" in lead and lead["email"]:
                if not _valid_email(lead["email"]):
                    lead.pop("email", None)
            if lead.get("email"):
                dbg["after_valid_email"] += 1

            # ── duplicate check (fingerprint primary, phone secondary) ─────
            if opts.skip_duplicates:
                if (fp is not None and fp in existing_fingerprints) or clean_phone in existing_phones:
                    skipped_duplicate += 1
                    # Fingerprint hit + valid incoming email: the existing lead may
                    # have been ingested email-less. Queue a fill-blanks-only update.
                    if fp is not None and fp in existing_fingerprints and lead.get("email"):
                        fill_candidates.setdefault(fp, lead)
                    continue

            # ── niche normalization ───────────────────────────────────────
            if opts.niche_slug_override:
                niche = opts.niche_slug_override
                if opts.normalize_niche:
                    niche = _normalize_niche(niche)
                lead["niche_slug"] = niche
            elif "niche_slug" in lead and lead["niche_slug"]:
                if opts.normalize_niche:
                    lead["niche_slug"] = _normalize_niche(lead["niche_slug"])

            # ── state override ────────────────────────────────────────────
            if opts.state_override:
                lead["state"] = opts.state_override.strip().upper()

            # ── pain_score ────────────────────────────────────────────────
            if "pain_score" in lead:
                try:
                    lead["pain_score"] = int(float(lead["pain_score"]))
                except (ValueError, TypeError):
                    lead["pain_score"] = opts.default_pain_score
            else:
                lead["pain_score"] = opts.default_pain_score

            # ── google_stars / google_review_count ────────────────────────
            for float_field in ["google_stars"]:
                if float_field in lead and lead[float_field]:
                    try:
                        lead[float_field] = float(lead[float_field])
                    except (ValueError, TypeError):
                        lead.pop(float_field, None)

            for int_field in ["google_review_count"]:
                if int_field in lead and lead[int_field]:
                    try:
                        lead[int_field] = int(float(lead[int_field]))
                    except (ValueError, TypeError):
                        lead.pop(int_field, None)

            # ── defaults ──────────────────────────────────────────────────
            lead["is_active"] = True
            lead["enrichment_stage"] = 0

            # ── strip empty strings ───────────────────────────────────────
            lead = {k: v for k, v in lead.items() if v != "" and v is not None}

            # ── derive business_name when source is blank ─────────────────
            if not lead.get("business_name"):
                derived = _derive_business_name(lead.get("website"), lead.get("email"))
                if derived:
                    lead["business_name"] = derived
                    fp = _compute_fingerprint(clean_phone, derived)
                else:
                    logger.info(
                        f"[csv-import] row {row_num}: no derivable business_name — skipping"
                    )
                    skipped_invalid += 1
                    continue

            # ── pipeline-consistent fields ────────────────────────────────
            lead["fingerprint"] = fp  # may be None for un-parseable phones
            lead["source_file"] = filename
            lead["contactable"] = bool(lead.get("email"))

            # ── queue for bulk insert (actual insert happens after loop) ───
            to_insert.append((row_num, lead))
            if lead.get("email"):
                dbg["queued_with_email"] += 1
            existing_phones.add(clean_phone)  # update local set (intra-batch dedup)
            if fp:
                existing_fingerprints.add(fp)  # intra-batch fingerprint dedup

        except Exception as e:
            failed += 1
            logger.error(f"[csv-import] Failed row {row_num}: {e}")
            failed_rows.append({"row": row_num, "data": row, "reason": str(e)})

    # ── bulk upsert: ON CONFLICT (fingerprint) DO NOTHING ────────────────────
    # Already-present rows are silently skipped; only genuinely new rows land.
    # res.data contains only inserted rows, so len(res.data) = actual inserts
    # and len(batch) - len(res.data) = DB-level duplicate skips.
    BULK_BATCH = 500
    for i in range(0, len(to_insert), BULK_BATCH):
        pair_batch = to_insert[i:i + BULK_BATCH]
        lead_batch = [lead for (_rn, lead) in pair_batch]
        try:
            res = db.table("leads").upsert(
                lead_batch, on_conflict="fingerprint", ignore_duplicates=True
            ).execute()
            n_inserted = len(res.data) if res.data else 0
            dbg["inserted_with_email"] += sum(1 for r in (res.data or []) if r.get("email"))
            imported += n_inserted
            skipped_duplicate += len(lead_batch) - n_inserted
        except Exception as bulk_err:
            # One bad row shouldn't sink the batch — fall back to per-row for this batch only
            logger.warning(f"[csv-import] Bulk upsert failed at offset {i}, retrying per-row: {bulk_err}")
            for rnum, lead in pair_batch:
                try:
                    res = db.table("leads").upsert(
                        [lead], on_conflict="fingerprint", ignore_duplicates=True
                    ).execute()
                    if res.data:
                        imported += 1
                    else:
                        skipped_duplicate += 1
                except Exception as row_err:
                    err_str = str(row_err)
                    if "23505" in err_str or "duplicate key" in err_str.lower():
                        skipped_duplicate += 1
                    else:
                        failed += 1
                        logger.error(f"[csv-import] Failed row {rnum} insert: {row_err}")
                        failed_rows.append({"row": rnum, "data": lead, "reason": str(row_err)})

    # ── fill-on-conflict: backfill blank email (and blank fields) on leads that
    # already exist under the same fingerprint. Never overwrites a non-empty value.
    if fill_candidates:
        email_filled = _fill_blank_fields(db, fill_candidates)

    if os.getenv("CSV_IMPORT_DEBUG", "").lower() in {"1", "true", "yes", "on"}:
        logger.info(f"[csv-import][debug] {filename}: {dbg} conflict_email_candidates="
                    f"{len(fill_candidates)} email_filled={email_filled}")

    logger.info(
        f"[csv-import] {filename}: {imported} inserted, {email_filled} email-filled, "
        f"{skipped_duplicate} skipped-duplicate, "
        f"{skipped_invalid} skipped-invalid"
    )

    total_rows = len(rows)
    skipped_total = skipped_duplicate + skipped_invalid

    # ── log to import_log ──────────────────────────────────────────────────
    niche_for_log = opts.niche_slug_override or None
    try:
        db.table("import_log").insert({
            "filename": filename,
            "total_rows": total_rows,
            "imported": imported,
            "skipped_duplicate": skipped_duplicate,
            "skipped_invalid": skipped_invalid,
            "failed": failed,
            "niche_slug": niche_for_log,
            "field_mapping": opts.field_mapping,
            "options": {
                "normalize_niche": opts.normalize_niche,
                "skip_duplicates": opts.skip_duplicates,
                "default_pain_score": opts.default_pain_score,
                "state_override": opts.state_override,
            },
        }).execute()
    except Exception as e:
        logger.warning(f"[csv-import] Could not write to import_log: {e}")

    # ── clean up the shared upload row now that it's imported ───────────────
    _delete_upload(db, upload_id)

    return {
        "status": "complete",
        "upload_id": upload_id,
        "filename": filename,
        "total_rows": total_rows,
        "imported": imported,
        "email_filled": email_filled,
        "skipped_duplicate": skipped_duplicate,
        "skipped_invalid": skipped_invalid,
        "failed": failed,
        "skipped_total": skipped_total,
        "failed_rows": failed_rows[:100],  # cap response size
    }


# ── GET /csv/imports ──────────────────────────────────────────────────────────

@router.get("/csv/imports")
async def list_imports(db=Depends(get_db)):
    """Return last 50 imports from import_log."""
    res = (
        db.table("import_log")
        .select("id, filename, total_rows, imported, skipped_duplicate, skipped_invalid, failed, niche_slug, imported_at")
        .order("imported_at", desc=True)
        .limit(50)
        .execute()
    )
    return {"imports": res.data or [], "count": len(res.data or [])}


# ── GET /csv/imports/{import_id} ──────────────────────────────────────────────

@router.get("/csv/imports/{import_id}")
async def get_import(import_id: str, db=Depends(get_db)):
    """Return full details for a single import log entry."""
    res = db.table("import_log").select("*").eq("id", import_id).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail=f"Import '{import_id}' not found.")
    return res.data[0]


# ── DELETE /csv/uploads/{upload_id} ──────────────────────────────────────────

@router.delete("/csv/uploads/{upload_id}")
async def delete_upload(upload_id: str, db=Depends(get_db)):
    """Remove an upload session from the shared store."""
    if not _delete_upload(db, upload_id):
        raise HTTPException(status_code=404, detail=f"Upload ID '{upload_id}' not found.")
    return {"status": "deleted", "upload_id": upload_id}

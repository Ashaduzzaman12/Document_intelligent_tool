"""Application services used by the HTTP layer: uploads, reads, corrections, reprocessing."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import unicodedata
import uuid
from pathlib import Path
from typing import BinaryIO

from .config import ALLOWED_EXTENSIONS, Settings
from .db import Database
from .extraction.normalize import (norm_invoice_no, norm_name, normalize_currency_code, parse_amount, parse_date)
from .extraction.schema import REQUIRED_FIELDS
from .jobqueue import JobQueue
from .validation import needs_review, validate_invoice
from .validation.relations import reconcile, refresh_status


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details


# ------------------------------------------------------------------ uploads
def sanitize_filename(name: str) -> str:
    name = unicodedata.normalize("NFKC", name or "upload")
    name = os.path.basename(name.replace("\\", "/"))
    name = re.sub(r"[^\w.\- ()]+", "_", name, flags=re.UNICODE).strip(" .")
    return (name or "upload")[:150]


def save_upload(db: Database, s: Settings, queue: JobQueue, filename: str, fileobj: BinaryIO) -> dict:
    clean = sanitize_filename(filename)
    ext = clean.rsplit(".", 1)[-1].lower() if "." in clean else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise ApiError(415, "unsupported_extension",
                       f"'{clean}': extension .{ext or '?'} is not supported (allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))})")
    doc_id = uuid.uuid4().hex
    stored = f"{doc_id}.{ext}"
    dest = s.upload_dir / stored
    s.upload_dir.mkdir(parents=True, exist_ok=True)
    h, size = hashlib.sha256(), 0
    try:
        with open(dest, "xb") as out:
            while True:
                chunk = fileobj.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > s.max_upload_bytes:
                    raise ApiError(413, "file_too_large", f"'{clean}' exceeds the {s.max_upload_mb} MB limit")
                h.update(chunk)
                out.write(chunk)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    if size == 0:
        dest.unlink(missing_ok=True)
        raise ApiError(400, "empty_file", f"'{clean}' is empty")
    digest = h.hexdigest()
    now = time.time()
    with db.tx() as c:
        dup = c.execute("SELECT id FROM documents WHERE sha256=? ORDER BY created_at LIMIT 1", (digest,)).fetchone()
        c.execute("INSERT INTO documents(id,filename,stored_name,file_type,size_bytes,sha256,duplicate_of,status,stage,created_at,updated_at) "
                  "VALUES (?,?,?,?,?,?,?,'queued','queued',?,?)",
                  (doc_id, clean, stored, ext, size, digest, dup["id"] if dup else None, now, now))
        db.event(doc_id, "upload", f"received {clean} ({size} bytes)" + (f"; identical file already uploaded as {dup['id']}" if dup else ""))
        db.bump_version()
    queue.enqueue(doc_id)
    return get_document(db, doc_id)


# ------------------------------------------------------------------ reads
def _j(v, default):
    try:
        return json.loads(v) if v else default
    except (TypeError, ValueError):
        return default


def doc_row(r) -> dict:
    d = dict(r)
    d["created_at"] = d["created_at"]
    return d


def get_document(db: Database, doc_id: str, detail: bool = False) -> dict:
    c = db.conn()
    r = c.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    if r is None:
        raise ApiError(404, "not_found", "Document not found")
    d = doc_row(r)
    d.pop("stored_name", None)
    counts = c.execute(
        "SELECT SUM(status='needs_review') AS nr, SUM(status IN ('valid','approved')) AS ok FROM invoices WHERE document_id=?",
        (doc_id,)).fetchone()
    d["invoices_needing_review"] = int(counts["nr"] or 0)
    d["invoices_ok"] = int(counts["ok"] or 0)
    if detail:
        d["events"] = [dict(e) for e in c.execute("SELECT stage,level,message,duration_ms,ts FROM processing_events WHERE document_id=? ORDER BY id", (doc_id,))]
        d["pages"] = [dict(p) for p in c.execute(
            "SELECT page_no,label,method,char_count,ocr_confidence,error FROM pages WHERE document_id=? ORDER BY page_no LIMIT 2000", (doc_id,))]
        d["invoices"] = [get_invoice(db, i["id"]) for i in c.execute("SELECT id FROM invoices WHERE document_id=? ORDER BY segment_index", (doc_id,))]
    return d


def list_documents(db: Database, status: str | None, limit: int, offset: int) -> dict:
    c = db.conn()
    where, args = "", []
    if status:
        where, args = "WHERE status=?", [status]
    total = c.execute(f"SELECT COUNT(*) FROM documents {where}", args).fetchone()[0]
    rows = c.execute(f"SELECT * FROM documents {where} ORDER BY created_at DESC LIMIT ? OFFSET ?", (*args, limit, offset)).fetchall()
    items = []
    for r in rows:
        d = doc_row(r); d.pop("stored_name", None)
        n = c.execute("SELECT SUM(status='needs_review') FROM invoices WHERE document_id=?", (r["id"],)).fetchone()[0]
        d["invoices_needing_review"] = int(n or 0)
        items.append(d)
    return {"total": total, "limit": limit, "offset": offset, "items": items}


def get_invoice(db: Database, invoice_id: int) -> dict:
    c = db.conn()
    r = c.execute("SELECT i.*, d.filename, d.file_type FROM invoices i JOIN documents d ON d.id=i.document_id WHERE i.id=?",
                  (invoice_id,)).fetchone()
    if r is None:
        raise ApiError(404, "not_found", "Invoice not found")
    inv = {k: r[k] for k in ("id", "document_id", "filename", "file_type", "segment_index", "page_start", "page_end", "source_ref",
                              "invoice_number", "invoice_date", "supplier_name", "customer_name", "subtotal", "tax", "total",
                              "currency", "extraction_method", "ocr_confidence", "review_status", "status", "corrected")}
    inv["line_items"] = _j(r["line_items"], [])
    inv["extras"] = _j(r["extras"], {})
    inv["confidence"] = _j(r["confidence"], {})
    inv["evidence"] = _j(r["evidence"], {})
    inv["extraction_warnings"] = _j(r["extraction_warnings"], [])
    inv["issues"] = [{**dict(i), "details": _j(i["details"], None)} for i in c.execute(
        "SELECT id,origin,code,severity,field,message,details FROM validation_issues WHERE invoice_id=? "
        "ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END, id", (invoice_id,))]
    inv["corrections"] = [dict(x) for x in c.execute(
        "SELECT field,old_value,new_value,created_at FROM corrections WHERE invoice_id=? ORDER BY id", (invoice_id,))]
    inv["cross_checks"] = [{**dict(x), "differences": _j(x["differences"], [])} for x in c.execute(
        "SELECT id,kind,result,differences,left_invoice_id,right_invoice_id FROM cross_checks "
        "WHERE left_invoice_id=? OR right_invoice_id=?", (invoice_id, invoice_id))]
    return inv


def get_pages(db: Database, doc_id: str, start: int = 1, count: int = 20) -> dict:
    c = db.conn()
    if c.execute("SELECT 1 FROM documents WHERE id=?", (doc_id,)).fetchone() is None:
        raise ApiError(404, "not_found", "Document not found")
    rows = c.execute("SELECT page_no,label,method,text,ocr_confidence,error FROM pages WHERE document_id=? AND page_no>=? "
                     "ORDER BY page_no LIMIT ?", (doc_id, start, min(count, 100))).fetchall()
    return {"document_id": doc_id, "pages": [dict(r) for r in rows]}


def list_invoices(db: Database, status: str | None, limit: int, offset: int) -> dict:
    c = db.conn()
    where, args = "", []
    if status:
        where, args = "WHERE i.status=?", [status]
    total = c.execute(f"SELECT COUNT(*) FROM invoices i {where}", args).fetchone()[0]
    ids = [r["id"] for r in c.execute(f"SELECT i.id FROM invoices i {where} ORDER BY i.id DESC LIMIT ? OFFSET ?", (*args, limit, offset))]
    return {"total": total, "limit": limit, "offset": offset, "items": [get_invoice(db, i) for i in ids]}


def stats(db: Database) -> dict:
    c = db.conn()
    by_status = {r["status"]: r["n"] for r in c.execute("SELECT status, COUNT(*) AS n FROM documents GROUP BY status")}
    inv = c.execute("SELECT COUNT(*) n, SUM(status='needs_review') nr, SUM(status='approved') ap FROM invoices").fetchone()
    t = c.execute("SELECT AVG(processing_ms) a, MAX(processing_ms) m FROM documents WHERE processing_ms IS NOT NULL").fetchone()
    return {"documents": by_status, "invoices": {"total": inv["n"], "needs_review": int(inv["nr"] or 0), "approved": int(inv["ap"] or 0)},
            "avg_processing_ms": round(t["a"] or 0), "max_processing_ms": t["m"] or 0,
            "queue": {r["status"]: r["n"] for r in c.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")}}


# ------------------------------------------------------------------ corrections
EDITABLE = ["invoice_number", "invoice_date", "supplier_name", "customer_name", "subtotal", "tax", "total", "currency"]


def _coerce(field: str, value):
    """Validate and normalise a user-supplied value.  '' / null clears the field."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if field in ("subtotal", "tax", "total"):
        v = parse_amount(value)
        if v is None:
            raise ApiError(422, "invalid_value", f"'{field}' must be a number", {"field": field})
        return v
    if field == "invoice_date":
        iso, _ = parse_date(value)
        if iso is None:
            raise ApiError(422, "invalid_value", "'invoice_date' must be a valid date (e.g. 2025-03-31)", {"field": field})
        return iso
    if field == "currency":
        code = normalize_currency_code(value)
        if code is None:
            raise ApiError(422, "invalid_value", "'currency' must be a 3-letter ISO code", {"field": field})
        return code
    s = re.sub(r"\s+", " ", str(value)).strip()
    if len(s) > 200:
        raise ApiError(422, "invalid_value", f"'{field}' is too long", {"field": field})
    return s


def _coerce_items(items) -> list[dict]:
    if not isinstance(items, list) or len(items) > 2000:
        raise ApiError(422, "invalid_value", "'line_items' must be a list (max 2000)")
    out = []
    for n, it in enumerate(items, start=1):
        if not isinstance(it, dict):
            raise ApiError(422, "invalid_value", f"line item {n} must be an object")
        row = {"description": (re.sub(r"\s+", " ", str(it.get("description") or "")).strip()[:300]) or None}
        for k in ("quantity", "unit_price", "amount"):
            raw = it.get(k)
            v = None if raw in (None, "") else parse_amount(raw)
            if raw not in (None, "") and v is None:
                raise ApiError(422, "invalid_value", f"line item {n}: '{k}' must be a number")
            row[k] = v
        out.append(row)
    return out


def apply_correction(db: Database, s: Settings, invoice_id: int, body: dict) -> dict:
    if not isinstance(body, dict):
        raise ApiError(400, "bad_request", "JSON object expected")
    fields = body.get("fields") or {}
    if not isinstance(fields, dict):
        raise ApiError(422, "invalid_value", "'fields' must be an object")
    unknown = [k for k in fields if k not in EDITABLE]
    if unknown:
        raise ApiError(422, "unknown_field", f"Fields not editable: {', '.join(unknown)}", {"fields": unknown})
    new_vals = {k: _coerce(k, v) for k, v in fields.items()}
    new_items = _coerce_items(body["line_items"]) if "line_items" in body else None
    approve = bool(body.get("approve"))
    now = time.time()
    with db.tx() as c:
        r = c.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        if r is None:
            raise ApiError(404, "not_found", "Invoice not found")
        conf, evid = _j(r["confidence"], {}), _j(r["evidence"], {})
        sets, args = [], []
        for k, v in new_vals.items():
            old = r[k]
            if old == v:
                continue
            c.execute("INSERT INTO corrections(invoice_id,field,old_value,new_value,created_at) VALUES (?,?,?,?,?)",
                      (invoice_id, k, None if old is None else str(old), None if v is None else str(v), now))
            sets.append(f"{k}=?"); args.append(v)
            if v is None:
                conf.pop(k, None); evid.pop(k, None)
            else:
                conf[k] = 1.0; evid[k] = "manual correction"
            if k == "invoice_number":
                sets.append("invoice_number_norm=?"); args.append(norm_invoice_no(v))
            if k == "supplier_name":
                sets.append("supplier_norm=?"); args.append(norm_name(v))
        if new_items is not None and new_items != _j(r["line_items"], []):
            c.execute("INSERT INTO corrections(invoice_id,field,old_value,new_value,created_at) VALUES (?,?,?,?,?)",
                      (invoice_id, "line_items", r["line_items"], json.dumps(new_items), now))
            sets.append("line_items=?"); args.append(json.dumps(new_items))
        if sets:
            sets += ["confidence=?", "evidence=?", "corrected=1"]
            args += [json.dumps(conf), json.dumps(evid)]
        sets.append("review_status=?"); args.append("approved" if approve else "pending")
        sets.append("updated_at=?"); args.append(now)
        c.execute(f"UPDATE invoices SET {', '.join(sets)} WHERE id=?", (*args, invoice_id))
        _revalidate(db, s, invoice_id)
        _refresh_document(db, r["document_id"])
        db.bump_version()
    return get_invoice(db, invoice_id)


def approve_invoice(db: Database, s: Settings, invoice_id: int) -> dict:
    return apply_correction(db, s, invoice_id, {"approve": True})


def _revalidate(db: Database, s: Settings, invoice_id: int) -> None:
    c = db.conn()
    r = c.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    inv = {k: r[k] for k in r.keys()}
    inv["line_items"] = _j(r["line_items"], [])
    inv["confidence"] = _j(r["confidence"], {})
    inv["warnings"] = _j(r["extraction_warnings"], [])
    # a user-confirmed value removes the extraction-time ambiguity warning for the date
    if r["corrected"]:
        inv["warnings"] = [w for w in inv["warnings"] if "ambiguous" not in w or "date" not in w] if "invoice_date" in inv["confidence"] and inv["confidence"]["invoice_date"] >= 1.0 else inv["warnings"]
    issues = validate_invoice(inv, s)
    c.execute("DELETE FROM validation_issues WHERE invoice_id=? AND origin='validation'", (invoice_id,))
    for it in issues:
        c.execute("INSERT INTO validation_issues(invoice_id,document_id,origin,code,severity,field,message,details,created_at) "
                  "VALUES (?,?,'validation',?,?,?,?,?,?)",
                  (invoice_id, r["document_id"], it["code"], it["severity"], it["field"], it["message"],
                   json.dumps(it["details"]) if it["details"] else None, time.time()))
    reconcile(db, s, invoice_id)


def _refresh_document(db: Database, doc_id: str) -> None:
    c = db.conn()
    rows = c.execute("SELECT status FROM invoices WHERE document_id=?", (doc_id,)).fetchall()
    if not rows:
        return
    status = "needs_review" if any(x["status"] == "needs_review" for x in rows) else "completed"
    c.execute("UPDATE documents SET status=?, updated_at=? WHERE id=? AND status IN ('completed','needs_review')",
              (status, time.time(), doc_id))
    # counterpart documents may have changed status through reconcile()
    for r in c.execute("SELECT DISTINCT document_id FROM invoices WHERE invoice_number_norm IN "
                       "(SELECT invoice_number_norm FROM invoices WHERE document_id=? AND invoice_number_norm IS NOT NULL)", (doc_id,)):
        if r["document_id"] != doc_id:
            rr = c.execute("SELECT status FROM invoices WHERE document_id=?", (r["document_id"],)).fetchall()
            st = "needs_review" if any(x["status"] == "needs_review" for x in rr) else "completed"
            c.execute("UPDATE documents SET status=?, updated_at=? WHERE id=? AND status IN ('completed','needs_review')",
                      (st, time.time(), r["document_id"]))


# ------------------------------------------------------------------ reprocessing
def reprocess(db: Database, queue: JobQueue, doc_id: str, force: bool = False) -> dict:
    c = db.conn()
    r = c.execute("SELECT status FROM documents WHERE id=?", (doc_id,)).fetchone()
    if r is None:
        raise ApiError(404, "not_found", "Document not found")
    if r["status"] in ("queued", "processing"):
        raise ApiError(409, "in_progress", "Document is already queued or processing")
    if r["status"] != "failed" and not force:
        raise ApiError(409, "not_failed", "Only failed documents are re-processed by default; pass force=true to re-run "
                                          "(this discards extracted data and manual corrections)")
    with db.tx():
        db.event(doc_id, "reprocess", "re-processing requested" + (" (forced)" if force else ""))
    queue.enqueue(doc_id)
    return get_document(db, doc_id)


def reprocess_all_failed(db: Database, queue: JobQueue) -> dict:
    ids = [r["id"] for r in db.conn().execute("SELECT id FROM documents WHERE status='failed'")]
    for i in ids:
        with db.tx():
            db.event(i, "reprocess", "re-processing requested (bulk)")
        queue.enqueue(i)
    return {"requeued": len(ids), "document_ids": ids}


def delete_document(db: Database, s: Settings, doc_id: str) -> None:
    c = db.conn()
    r = c.execute("SELECT stored_name, status FROM documents WHERE id=?", (doc_id,)).fetchone()
    if r is None:
        raise ApiError(404, "not_found", "Document not found")
    if r["status"] == "processing":
        raise ApiError(409, "in_progress", "Document is being processed")
    with db.tx():
        affected = []
        for row in c.execute("SELECT invoice_number_norm n FROM invoices WHERE document_id=? AND invoice_number_norm IS NOT NULL", (doc_id,)).fetchall():
            affected += [x["id"] for x in c.execute("SELECT id FROM invoices WHERE invoice_number_norm=? AND document_id<>?", (row["n"], doc_id))]
        c.execute("DELETE FROM page_fts WHERE rowid IN (SELECT id FROM pages WHERE document_id=?)", (doc_id,))
        c.execute("DELETE FROM documents WHERE id=?", (doc_id,))
        for i in affected:
            reconcile(db, s, i)
        db.bump_version()
    (s.upload_dir / r["stored_name"]).unlink(missing_ok=True)

"""End-to-end processing of one stored document: process -> extract -> validate -> persist."""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from .config import Settings
from .db import Database
from .extraction import extract_invoices
from .extraction.llm import LLMClient
from .processing import ProcessingError, process_file
from .validation import needs_review, validate_invoice
from .validation.relations import reconcile

log = logging.getLogger("docintel.pipeline")


class Progress:
    """Throttled progress writer so 1000-page documents do not hammer the DB."""

    def __init__(self, db: Database, doc_id: str, lo: int, hi: int):
        self.db, self.doc_id, self.lo, self.hi = db, doc_id, lo, hi
        self._last = 0.0

    def __call__(self, done: int, total: int, stage: str) -> None:
        now = time.monotonic()
        if done < total and now - self._last < 0.4:
            return
        self._last = now
        pct = self.lo + int((self.hi - self.lo) * (done / max(1, total)))
        self.db.conn().execute(
            "UPDATE documents SET stage=?, progress=?, pages_done=?, page_count=?, updated_at=? WHERE id=?",
            (stage, pct, done, total, time.time(), self.doc_id))


def _set(db: Database, doc_id: str, **cols) -> None:
    cols["updated_at"] = time.time()
    sets = ", ".join(f"{k}=?" for k in cols)
    db.conn().execute(f"UPDATE documents SET {sets} WHERE id=?", (*cols.values(), doc_id))


def clear_results(db: Database, doc_id: str) -> list[int]:
    """Remove derived data for a document (before re-processing).

    Returns ids of *other* documents' invoices that shared an invoice number with a removed
    invoice; their duplicate/cross-check state must be recomputed afterwards.
    """
    c = db.conn()
    ids = [r["id"] for r in c.execute("SELECT id FROM invoices WHERE document_id=?", (doc_id,))]
    numbers = {r["invoice_number_norm"] for r in c.execute(
        "SELECT invoice_number_norm FROM invoices WHERE document_id=?", (doc_id,)) if r["invoice_number_norm"]}
    affected: list[int] = []
    for n in numbers:
        affected += [r["id"] for r in c.execute(
            "SELECT id FROM invoices WHERE invoice_number_norm=? AND document_id<>?", (n, doc_id))]
    c.execute("DELETE FROM page_fts WHERE rowid IN (SELECT id FROM pages WHERE document_id=?)", (doc_id,))
    c.execute("DELETE FROM pages WHERE document_id=?", (doc_id,))
    for i in ids:
        c.execute("DELETE FROM cross_checks WHERE left_invoice_id=? OR right_invoice_id=?", (i, i))
    c.execute("DELETE FROM invoices WHERE document_id=?", (doc_id,))
    return affected


def process_document(db: Database, s: Settings, doc_id: str, llm: LLMClient | None = None) -> str:
    """Run the pipeline for one document.  Returns the final status.

    Raises ProcessingError for document-level failures (the caller records them and decides on retry).
    """
    t0 = time.monotonic()
    row = db.conn().execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    if row is None:
        raise ProcessingError("not_found", f"document {doc_id} not found")
    path = s.upload_dir / row["stored_name"]
    if not path.exists():
        raise ProcessingError("file_missing", "Stored file is missing")

    with db.tx():
        affected = clear_results(db, doc_id)
        _set(db, doc_id, status="processing", stage="detect", progress=2, error=None, error_code=None,
             pages_done=0, ocr_pages=0, invoice_count=0)
        db.event(doc_id, "start", f"processing started (attempt {row['attempts']})")

    ext = Path(row["filename"]).suffix.lstrip(".")
    t = time.monotonic()
    content = process_file(path, s, claimed_ext=ext, progress=Progress(db, doc_id, 5, 70))
    db.event(doc_id, "extract_text",
             f"{content.file_type}: {len(content.pages)} page(s), {content.ocr_pages} via OCR",
             duration_ms=int((time.monotonic() - t) * 1000))
    for w in content.warnings[:20]:
        db.event(doc_id, "extract_text", w, level="warning")

    t = time.monotonic()
    _set(db, doc_id, stage="extract_fields", progress=72)
    invoices = extract_invoices(content, s, llm)
    db.event(doc_id, "extract_fields", f"{len(invoices)} invoice(s) found", duration_ms=int((time.monotonic() - t) * 1000))

    t = time.monotonic()
    _set(db, doc_id, stage="validate", progress=85)
    now = time.time()
    with db.tx():
        c = db.conn()
        # persist page text + FTS
        for p in content.pages:
            cur = c.execute(
                "INSERT INTO pages(document_id,page_no,label,method,text,char_count,ocr_confidence,error) VALUES (?,?,?,?,?,?,?,?)",
                (doc_id, p.page_no, p.label, p.method, p.text or "", p.char_count, p.ocr_confidence, p.error))
            if p.text:
                c.execute("INSERT INTO page_fts(rowid, text) VALUES (?,?)", (cur.lastrowid, p.text))
        new_ids: list[int] = []
        for seg, inv in enumerate(invoices):
            issues = validate_invoice(inv, s)
            status = "needs_review" if needs_review(issues) else "valid"
            cur = c.execute(
                "INSERT INTO invoices(document_id,segment_index,page_start,page_end,source_ref,invoice_number,invoice_number_norm,"
                "invoice_date,supplier_name,supplier_norm,customer_name,subtotal,tax,total,currency,line_items,extras,confidence,"
                "evidence,extraction_warnings,extraction_method,ocr_confidence,status,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (doc_id, seg, inv["page_start"], inv["page_end"], inv["source_ref"], inv["invoice_number"],
                 inv["invoice_number_norm"], inv["invoice_date"], inv["supplier_name"], inv["supplier_norm"],
                 inv["customer_name"], inv["subtotal"], inv["tax"], inv["total"], inv["currency"],
                 json.dumps(inv["line_items"]), json.dumps(inv["extras"]), json.dumps(inv["confidence"]),
                 json.dumps(inv["evidence"]), json.dumps(inv["warnings"]), inv["method"], inv["ocr_confidence"],
                 status, now, now))
            iid = cur.lastrowid
            new_ids.append(iid)
            for it in issues:
                c.execute("INSERT INTO validation_issues(invoice_id,document_id,origin,code,severity,field,message,details,created_at) "
                          "VALUES (?,?,'validation',?,?,?,?,?,?)",
                          (iid, doc_id, it["code"], it["severity"], it["field"], it["message"],
                           json.dumps(it["details"]) if it["details"] else None, now))
        # in-document duplicates + cross-document relations (serialised by the write transaction)
        for iid in new_ids + affected:
            reconcile(db, s, iid)
        statuses = [r["status"] for r in c.execute("SELECT status FROM invoices WHERE document_id=?", (doc_id,))]
        if not invoices:
            final = "needs_review"
            c.execute("INSERT INTO processing_events(document_id,stage,level,message,ts) VALUES (?,?,?,?,?)",
                      (doc_id, "extract_fields", "warning", "No invoice data could be identified in this document", now))
        else:
            final = "needs_review" if any(x == "needs_review" for x in statuses) else "completed"
        ms = int((time.monotonic() - t0) * 1000)
        _set(db, doc_id, status=final, stage="done", progress=100, invoice_count=len(invoices),
             page_count=len(content.pages), pages_done=len(content.pages), ocr_pages=content.ocr_pages, processing_ms=ms)
        db.event(doc_id, "validate", f"validation done: {final}", duration_ms=int((time.monotonic() - t) * 1000))
        db.bump_version()
    return final


def mark_failed(db: Database, doc_id: str, code: str, message: str, status: str = "failed") -> None:
    with db.tx():
        _set(db, doc_id, status=status, stage="failed", error_code=code, error=message[:500])
        db.event(doc_id, "failed", f"{code}: {message}", level="error")
        db.bump_version()

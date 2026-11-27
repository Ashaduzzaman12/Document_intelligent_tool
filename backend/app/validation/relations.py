"""Cross-document checks: duplicates, PDF<->PDF and PDF<->Excel reconciliation.

Invoices are linked by normalised invoice number.  Two invoices with the same number are
compared field by field:

  same "family" (document/scan vs document/scan, or sheet vs sheet)  -> DUPLICATE_INVOICE
  different family (e.g. PDF invoice vs Excel ledger row)             -> cross-verification:
        identical -> recorded as a 'match' (healthy), different -> CROSS_MISMATCH on both sides

Only the *newer* record of a duplicate pair is flagged, so exactly one of the two needs review.
Everything here runs inside the caller's DB transaction so concurrent workers cannot both miss
a duplicate.
"""
from __future__ import annotations

import json
import time

from ..config import Settings
from ..db import Database
from ..extraction.normalize import amounts_equal, name_similarity

SHEET_TYPES = {"xlsx", "xls", "csv"}


def family(file_type: str | None) -> str:
    return "sheet" if file_type in SHEET_TYPES else "doc"


def compare_invoices(a: dict, b: dict, tol: float) -> list[dict]:
    diffs: list[dict] = []
    for f in ("subtotal", "tax", "total"):
        if a[f] is not None and b[f] is not None and not amounts_equal(a[f], b[f], max(tol, 0.01)):
            diffs.append({"field": f, "left": a[f], "right": b[f]})
        elif (a[f] is None) != (b[f] is None):
            diffs.append({"field": f, "left": a[f], "right": b[f], "note": "present on one side only"})
    if a["invoice_date"] and b["invoice_date"] and a["invoice_date"] != b["invoice_date"]:
        diffs.append({"field": "invoice_date", "left": a["invoice_date"], "right": b["invoice_date"]})
    if a["currency"] and b["currency"] and a["currency"] != b["currency"]:
        diffs.append({"field": "currency", "left": a["currency"], "right": b["currency"]})
    if a["supplier_name"] and b["supplier_name"] and name_similarity(a["supplier_name"], b["supplier_name"]) < 0.8:
        diffs.append({"field": "supplier_name", "left": a["supplier_name"], "right": b["supplier_name"]})
    la, lb = json.loads(a["line_items"] or "[]"), json.loads(b["line_items"] or "[]")
    if la and lb and len(la) != len(lb):
        diffs.append({"field": "line_item_count", "left": len(la), "right": len(lb)})
    return diffs


def run_relations(db: Database, s: Settings, invoice_id: int) -> list[dict]:
    """(Re)compute relation issues for one invoice.  Returns the issues that were stored."""
    c = db.conn()
    me = c.execute("SELECT i.*, d.file_type, d.filename FROM invoices i JOIN documents d ON d.id=i.document_id "
                   "WHERE i.id=?", (invoice_id,)).fetchone()
    if me is None:
        return []
    c.execute("DELETE FROM validation_issues WHERE invoice_id=? AND origin='relation'", (invoice_id,))
    c.execute("DELETE FROM cross_checks WHERE left_invoice_id=? OR right_invoice_id=?", (invoice_id, invoice_id))
    if not me["invoice_number_norm"]:
        return []
    others = c.execute(
        "SELECT i.*, d.file_type, d.filename FROM invoices i JOIN documents d ON d.id=i.document_id "
        "WHERE i.invoice_number_norm=? AND i.id<>?", (me["invoice_number_norm"], invoice_id)).fetchall()
    now = time.time()
    issues: list[dict] = []
    for o in others:
        same_family = family(me["file_type"]) == family(o["file_type"])
        # different suppliers sharing an invoice number are independent invoices, not duplicates
        if me["supplier_name"] and o["supplier_name"] and name_similarity(me["supplier_name"], o["supplier_name"]) < 0.8:
            continue
        diffs = compare_invoices(dict(me), dict(o), s.amount_tolerance)
        newer = me["id"] > o["id"]
        left, right = (o["id"], me["id"]) if newer else (me["id"], o["id"])
        kind = f"{me['file_type'] if me['id'] > o['id'] else o['file_type']}-{o['file_type'] if me['id'] > o['id'] else me['file_type']}"
        if same_family:
            result = "duplicate" if not diffs else "mismatch"
            c.execute("INSERT INTO cross_checks(invoice_number_norm,left_invoice_id,right_invoice_id,kind,result,differences,created_at) "
                      "VALUES (?,?,?,?,?,?,?)", (me["invoice_number_norm"], left, right, kind, result, json.dumps(diffs), now))
            if newer:      # flag only the later record
                msg = (f"Duplicate of invoice {o['invoice_number']} in '{o['filename']}'" if not diffs else
                       f"Same invoice number as '{o['filename']}' but contents differ ({', '.join(d['field'] for d in diffs)})")
                issues.append({"code": "DUPLICATE_INVOICE", "severity": "error", "field": "invoice_number",
                               "message": msg, "details": {"other_invoice_id": o["id"], "other_document_id": o["document_id"],
                                                           "differences": diffs}})
        else:
            result = "match" if not diffs else "mismatch"
            c.execute("INSERT INTO cross_checks(invoice_number_norm,left_invoice_id,right_invoice_id,kind,result,differences,created_at) "
                      "VALUES (?,?,?,?,?,?,?)", (me["invoice_number_norm"], left, right, kind, result, json.dumps(diffs), now))
            if diffs:
                issues.append({"code": "CROSS_MISMATCH", "severity": "error", "field": diffs[0]["field"],
                               "message": f"Does not agree with '{o['filename']}': " +
                                          "; ".join(f"{d['field']} {d['left']} vs {d['right']}" for d in diffs[:4]),
                               "details": {"other_invoice_id": o["id"], "other_document_id": o["document_id"],
                                           "differences": diffs}})
    for it in issues:
        c.execute("INSERT INTO validation_issues(invoice_id,document_id,origin,code,severity,field,message,details,created_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?)",
                  (invoice_id, me["document_id"], "relation", it["code"], it["severity"], it["field"], it["message"],
                   json.dumps(it["details"]), now))
    return issues


def refresh_status(db: Database, invoice_id: int) -> str:
    """Recompute invoices.status from stored issues (+ approval)."""
    c = db.conn()
    row = c.execute("SELECT review_status FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    if row is None:
        return "valid"
    from .rules import REVIEW_WARNING_CODES
    flagged = c.execute(
        "SELECT 1 FROM validation_issues WHERE invoice_id=? AND (severity='error' OR code IN (%s)) LIMIT 1"
        % ",".join("?" * len(REVIEW_WARNING_CODES)), (invoice_id, *REVIEW_WARNING_CODES)).fetchone()
    status = "approved" if row["review_status"] == "approved" else ("needs_review" if flagged else "valid")
    c.execute("UPDATE invoices SET status=? WHERE id=?", (status, invoice_id))
    return status


def reconcile(db: Database, s: Settings, invoice_id: int) -> None:
    """Recompute relation issues for an invoice AND every other invoice sharing its number
    (their status can change when a new counterpart appears or a value is corrected)."""
    c = db.conn()
    row = c.execute("SELECT invoice_number_norm FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    ids = [invoice_id]
    if row and row["invoice_number_norm"]:
        ids += [r["id"] for r in c.execute(
            "SELECT id FROM invoices WHERE invoice_number_norm=? AND id<>?", (row["invoice_number_norm"], invoice_id))]
    for i in ids:
        run_relations(db, s, i)
        refresh_status(db, i)
        refresh_document_status(db, i)


def refresh_document_status(db: Database, invoice_id: int) -> None:
    """Keep the parent document's status in step with its invoices (a counterpart arriving later can
    flip an already-finished document to needs_review).  Documents still being processed are skipped."""
    c = db.conn()
    row = c.execute("SELECT document_id FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    if row is None:
        return
    sts = [r["status"] for r in c.execute("SELECT status FROM invoices WHERE document_id=?", (row["document_id"],))]
    new = "needs_review" if "needs_review" in sts else "completed"
    c.execute("UPDATE documents SET status=?, updated_at=? WHERE id=? AND status IN ('completed','needs_review') AND status<>?",
              (new, time.time(), row["document_id"], new))

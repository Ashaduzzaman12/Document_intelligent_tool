"""Validation rules, duplicate detection and PDF<->PDF / PDF<->Excel cross verification."""
import datetime as dt
import json

import pytest

from app.pipeline import process_document
from app.services import save_upload
from app.validation import needs_review, validate_invoice
from app.extraction.schema import empty_invoice


def base(**over):
    inv = empty_invoice()
    inv.update({"invoice_number": "INV-1", "invoice_date": "2024-03-01", "supplier_name": "Acme Ltd", "customer_name": "Zed Corp",
                "subtotal": 100.0, "tax": 10.0, "total": 110.0, "currency": "USD",
                "line_items": [{"description": "A", "quantity": 2.0, "unit_price": 25.0, "amount": 50.0},
                               {"description": "B", "quantity": 1.0, "unit_price": 50.0, "amount": 50.0}]})
    inv["confidence"] = {k: 0.95 for k in ("invoice_number", "invoice_date", "supplier_name", "customer_name", "total", "currency", "subtotal", "tax")}
    inv.update(over)
    return inv


def codes(inv, s, severity=None):
    return {i["code"] for i in validate_invoice(inv, s, today=dt.date(2025, 1, 1)) if severity in (None, i["severity"])}


def test_clean_invoice_has_no_errors(settings):
    issues = validate_invoice(base(), settings, today=dt.date(2025, 1, 1))
    assert not needs_review(issues) and not [i for i in issues if i["severity"] != "info"]


@pytest.mark.parametrize("field", ["invoice_number", "invoice_date", "supplier_name", "customer_name", "total", "currency"])
def test_missing_required_field(settings, field):
    c = codes(base(**{field: None}), settings, "error")
    assert "MISSING_FIELD" in c


def test_total_mismatch(settings):
    assert "TOTAL_MISMATCH" in codes(base(total=125.0), settings, "error")


def test_subtotal_vs_line_items_mismatch(settings):
    assert "SUBTOTAL_MISMATCH" in codes(base(subtotal=90.0, total=100.0), settings, "error")


def test_line_amount_mismatch(settings):
    inv = base(); inv["line_items"][0]["amount"] = 55.0
    c = codes(inv, settings, "error")
    assert "LINE_AMOUNT_MISMATCH" in c and "SUBTOTAL_MISMATCH" in c


def test_rounding_tolerance_respected(settings):
    assert "TOTAL_MISMATCH" not in codes(base(total=110.01), settings) and "TOTAL_MISMATCH" in codes(base(total=110.2), settings)


def test_tax_missing_but_total_differs_is_warned(settings):
    assert "TAX_NOT_FOUND" in codes(base(tax=None, total=110.0), settings, "warning")
    assert "TAX_NOT_FOUND" not in codes(base(tax=None, total=100.0), settings)


def test_total_without_subtotal_checked_against_lines(settings):
    assert "TOTAL_MISMATCH" in codes(base(subtotal=None, tax=None, total=90.0), settings)


@pytest.mark.parametrize("val,expected", [(-5.0, "NEGATIVE_AMOUNT"), (float("nan"), "INVALID_NUMBER"), (0.0, "ZERO_TOTAL")])
def test_numeric_sanity(settings, val, expected):
    inv = base(total=val)
    assert expected in codes(inv, settings)


def test_dates(settings):
    assert "INVALID_DATE" in codes(base(invoice_date="2024-13-45"), settings, "error")
    assert "DATE_IN_FUTURE" in codes(base(invoice_date="2030-01-01"), settings)
    assert "DATE_TOO_OLD" in codes(base(invoice_date="1985-01-01"), settings)


def test_ambiguous_date_forces_review(settings):
    inv = base(warnings=["invoice date is ambiguous (day/month order unknown); assumed day-first"])
    assert needs_review(validate_invoice(inv, settings, today=dt.date(2025, 1, 1)))


def test_low_confidence_and_poor_ocr_force_review(settings):
    inv = base(); inv["confidence"]["total"] = 0.3
    assert "LOW_CONFIDENCE" in codes(inv, settings) and needs_review(validate_invoice(inv, settings))
    inv2 = base(ocr_confidence=40.0)
    assert "OCR_LOW_QUALITY" in codes(inv2, settings)


def test_unusual_tax_rate_and_unknown_currency(settings):
    assert "TAX_RATE_UNUSUAL" in codes(base(tax=80.0, total=180.0), settings)
    assert "CURRENCY_UNKNOWN" in codes(base(currency="ZZZ"), settings)


def test_missing_line_items_warned(settings):
    assert "LINE_ITEMS_MISSING" in codes(base(line_items=[]), settings, "warning")


# ---------------------------------------------------------------- relations (DB level)
def _ingest(db, settings, queue, path):
    with open(path, "rb") as f:
        doc = save_upload(db, settings, queue, path.name, f)
    # run synchronously instead of via the worker thread
    db.conn().execute("DELETE FROM jobs WHERE document_id=?", (doc["id"],))
    process_document(db, settings, doc["id"])
    return doc["id"]


@pytest.fixture
def queue(db, settings):
    from app.jobqueue import JobQueue
    return JobQueue(db, settings)


def _issues(db, doc_id):
    return {r["code"] for r in db.conn().execute("SELECT code FROM validation_issues WHERE document_id=?", (doc_id,))}


def test_duplicate_invoice_flags_only_the_newer_record(db, settings, queue, digital_pdf, make_inv, tmp_path):
    inv = make_inv()
    p1, _ = digital_pdf(inv, name="a.pdf"); p2, _ = digital_pdf(inv, layout="B", name="b.pdf")
    d1, d2 = _ingest(db, settings, queue, p1), _ingest(db, settings, queue, p2)
    assert "DUPLICATE_INVOICE" not in _issues(db, d1) and "DUPLICATE_INVOICE" in _issues(db, d2)
    st = db.conn().execute("SELECT status FROM documents WHERE id=?", (d2,)).fetchone()[0]
    assert st == "needs_review"


def test_same_number_different_supplier_is_not_a_duplicate(db, settings, queue, digital_pdf, make_inv):
    a, b = make_inv(), make_inv()
    b["invoice_number"] = a["invoice_number"]; b["supplier_name"] = "Completely Different Vendor Ltd"
    d1 = _ingest(db, settings, queue, digital_pdf(a, name="a.pdf")[0])
    d2 = _ingest(db, settings, queue, digital_pdf(b, name="b.pdf")[0])
    assert "DUPLICATE_INVOICE" not in _issues(db, d1) | _issues(db, d2)


def test_same_number_same_supplier_different_amounts_flags_conflict(db, settings, queue, digital_pdf, make_inv):
    a = make_inv(); b = json.loads(json.dumps(a)); b["total"] += 50; b["tax"] += 50
    _ingest(db, settings, queue, digital_pdf(a, name="a.pdf")[0])
    d2 = _ingest(db, settings, queue, digital_pdf(b, name="b.pdf")[0])
    row = db.conn().execute("SELECT message FROM validation_issues WHERE document_id=? AND code='DUPLICATE_INVOICE'", (d2,)).fetchone()
    assert row and "differ" in row["message"]


def test_pdf_excel_cross_check_match_and_mismatch(db, settings, queue, digital_pdf, make_inv, tmp_path):
    from eval.generate_dataset import write_xlsx_form
    good, bad = make_inv(), make_inv()
    for inv, tag in ((good, "g"), (bad, "b")):
        _ingest(db, settings, queue, digital_pdf(inv, name=f"{tag}.pdf")[0])
    x_good = tmp_path / "g.xlsx"; write_xlsx_form(x_good, good)
    bad_x = json.loads(json.dumps(bad)); bad_x["total"] += 33; bad_x["tax"] += 33
    x_bad = tmp_path / "b.xlsx"; write_xlsx_form(x_bad, bad_x)
    dg, db_ = _ingest(db, settings, queue, x_good), _ingest(db, settings, queue, x_bad)
    res = {r["invoice_number_norm"]: r["result"] for r in db.conn().execute("SELECT invoice_number_norm, result FROM cross_checks")}
    assert sorted(res.values()) == ["match", "mismatch"]
    assert "CROSS_MISMATCH" not in _issues(db, dg) and "CROSS_MISMATCH" in _issues(db, db_)
    # the PDF side of the mismatching pair is flagged as well
    pdf_doc = db.conn().execute("SELECT d.id FROM documents d WHERE d.filename='b.pdf'").fetchone()[0]
    assert "CROSS_MISMATCH" in _issues(db, pdf_doc)


def test_deleting_counterpart_clears_relation_issue(db, settings, queue, digital_pdf, make_inv):
    from app.services import delete_document
    inv = make_inv()
    d1 = _ingest(db, settings, queue, digital_pdf(inv, name="a.pdf")[0])
    d2 = _ingest(db, settings, queue, digital_pdf(inv, name="b.pdf")[0])
    assert "DUPLICATE_INVOICE" in _issues(db, d2)
    delete_document(db, settings, d1)
    assert db.conn().execute("SELECT COUNT(*) FROM cross_checks").fetchone()[0] == 0


def test_earlier_document_status_flips_when_conflicting_counterpart_arrives(db, settings, queue, digital_pdf, make_inv, tmp_path):
    from eval.generate_dataset import write_xlsx_form
    inv = make_inv()
    pdf_doc = _ingest(db, settings, queue, digital_pdf(inv, name="first.pdf")[0])
    st = lambda d: db.conn().execute("SELECT status FROM documents WHERE id=?", (d,)).fetchone()[0]
    assert st(pdf_doc) == "completed"
    bad = json.loads(json.dumps(inv)); bad["total"] += 33; bad["tax"] += 33
    x = tmp_path / "ledger.xlsx"; write_xlsx_form(x, bad)
    _ingest(db, settings, queue, x)
    assert st(pdf_doc) == "needs_review"          # previously stayed 'completed' although an invoice needed review

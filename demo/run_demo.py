#!/usr/bin/env python3
"""One-command demo of the whole system.

    python demo/run_demo.py            # generate sample docs, start the app, process them, print results
    python demo/run_demo.py --serve    # same, then keep the server (and UI) running on http://localhost:8000
    python demo/run_demo.py --url http://localhost:8000   # use an already running server instead

Needs only the backend requirements (+ tesseract, poppler).  Sample documents are written to demo/sample_documents/.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "backend"))

import requests  # noqa: E402

from eval.generate_dataset import (degrade, make_invoice, make_pdf, render_pdf_to_images,  # noqa: E402
                                   write_csv_flat, write_xlsx_form, write_xlsx_summary)

OUT = HERE / "sample_documents"


def build_samples() -> dict:
    """Create a small, story-driven set of documents. Returns {filename: what it demonstrates}."""
    import shutil
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    rng, used = random.Random(2026), set()
    mk = lambda **k: make_invoice(rng, used, k)  # noqa: E731
    story: dict[str, str] = {}

    a = mk(); make_pdf(OUT / "01_clean_digital_invoice.pdf", [a], "A", "long", "us", set())
    story["01_clean_digital_invoice.pdf"] = "digital PDF -> everything extracted, no issues"

    b = mk(n_items=3); b["total"] += 40
    make_pdf(OUT / "02_wrong_total.pdf", [b], "B", "iso", "us", set())
    story["02_wrong_total.pdf"] = "printed total is wrong -> TOTAL_MISMATCH, needs review"

    c = mk(); make_pdf(OUT / "03_missing_customer_and_date.pdf", [c], "C", "short", "us", {"customer_name", "invoice_date"})
    story["03_missing_customer_and_date.pdf"] = "fields absent -> returned as null (not invented) + MISSING_FIELD"

    d = [mk() for _ in range(3)]; make_pdf(OUT / "04_three_invoices_in_one_pdf.pdf", d, "A", "iso", "us", set())
    story["04_three_invoices_in_one_pdf.pdf"] = "one PDF, three invoices -> segmented"

    e = mk(n_items=3)
    for k in range(40):
        e["line_items"].append({"description": f"Extra service #{k}", "quantity": 1.0, "unit_price": 3.0, "amount": 3.0})
    e["subtotal"] = round(sum(i["amount"] for i in e["line_items"]), 2); e["tax"] = 0.0; e["total"] = e["subtotal"]
    make_pdf(OUT / "05_multi_page_invoice.pdf", [e], "B", "iso", "us", set())
    story["05_multi_page_invoice.pdf"] = "one invoice over several pages, 43 line items -> merged"

    for name, lvl, ext in (("06_scanned_clean.png", "clean", "png"), ("07_scanned_skewed_noisy.jpg", "mild", "jpg"),
                           ("08_scanned_poor_quality.png", "poor", "png")):
        inv = mk(); tmp = OUT / "_t.pdf"; make_pdf(tmp, [inv], "A", "iso", "us", set())
        img = degrade(render_pdf_to_images(tmp)[0], rng, lvl); tmp.unlink()
        img.convert("RGB").save(OUT / name, "JPEG", quality=85) if ext == "jpg" else img.save(OUT / name)
        story[name] = f"OCR ({lvl} quality)" + (" -> low confidence, flagged for review" if lvl == "poor" else "")

    inv = mk(); tmp = OUT / "_t.pdf"; make_pdf(tmp, [inv], "B", "iso", "us", set())
    img = degrade(render_pdf_to_images(tmp)[0], rng, "mild"); tmp.unlink()
    img.convert("RGB").save(OUT / "09_scanned_as_pdf.pdf", "PDF", resolution=150)
    story["09_scanned_as_pdf.pdf"] = "image-only PDF -> per-page OCR fallback"

    write_xlsx_summary(OUT / "10_ledger_two_sheets.xlsx", [mk() for _ in range(4)])
    story["10_ledger_two_sheets.xlsx"] = "Excel: summary sheet + line-items sheet joined by invoice number"
    write_csv_flat(OUT / "11_flat_export.csv", [mk() for _ in range(3)], ";")
    story["11_flat_export.csv"] = "semicolon CSV, one row per line item -> grouped into invoices"

    dup = mk()
    make_pdf(OUT / "12_duplicate_original.pdf", [dup], "A", "iso", "us", set())
    make_pdf(OUT / "13_duplicate_resend.pdf", [dup], "C", "short", "us", set())
    story["12_duplicate_original.pdf"] = "first copy of an invoice"
    story["13_duplicate_resend.pdf"] = "same invoice re-sent in another layout -> DUPLICATE_INVOICE"

    pair = mk(); make_pdf(OUT / "14_cross_check_invoice.pdf", [pair], "B", "iso", "us", set())
    other = json.loads(json.dumps(pair)); other["total"] += 33; other["tax"] += 33
    write_xlsx_form(OUT / "15_cross_check_erp_export.xlsx", other)
    story["14_cross_check_invoice.pdf"] = "PDF invoice ..."
    story["15_cross_check_erp_export.xlsx"] = "... vs ERP export with a different total -> CROSS_MISMATCH on both"

    (OUT / "16_corrupted.pdf").write_bytes((OUT / "01_clean_digital_invoice.pdf").read_bytes()[:150])
    story["16_corrupted.pdf"] = "truncated file -> fails cleanly with a reason, reprocessable"
    (OUT / "17_wrong_extension.png").write_bytes(b"MZ" + bytes(200))
    story["17_wrong_extension.png"] = "binary junk named .png -> rejected as corrupt"
    (OUT / "README.txt").write_text("\n".join(f"{k:36s} {v}" for k, v in story.items()) + "\n")
    return story


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url"); ap.add_argument("--serve", action="store_true")
    a = ap.parse_args()
    story = build_samples()
    print(f"Created {len(story)} sample documents in {OUT}\n")

    srv = None
    if a.url:
        base, sess = a.url.rstrip("/"), requests.Session()
    else:
        from eval.server import LiveServer
        srv = LiveServer(workers=2)
        if a.serve:
            srv.settings.data_dir = HERE / "demo_data"; srv.settings.data_dir.mkdir(exist_ok=True)
        srv.__enter__()
        base, sess = srv.base, srv.session
        print(f"App running at {base}\n")

    files = sorted(p for p in OUT.iterdir() if p.suffix != ".txt")
    t0 = time.time()
    r = sess.post(f"{base}/api/documents", files=[("files", (p.name, p.read_bytes())) for p in files]).json()
    ids = {x["filename"]: x["id"] for x in r["accepted"]}
    for rej in r["rejected"]:
        print("rejected:", rej["filename"], rej["error"]["message"])
    print(f"Uploaded {len(ids)} files, processing in the background ...")
    while True:
        st = sess.get(f"{base}/api/stats").json()["queue"]
        if st.get("queued", 0) + st.get("running", 0) == 0:
            break
        time.sleep(0.4)
    print(f"All done in {time.time() - t0:.1f}s\n")

    print(f"{'file':34s} {'status':13s} {'inv':>3s}  what happened")
    print("-" * 110)
    for name in sorted(ids):
        d = sess.get(f"{base}/api/documents/{ids[name]}").json()
        codes = sorted({i['code'] for inv in d['invoices'] for i in inv['issues'] if i['severity'] != 'info'})
        note = d["error_code"] if d["status"] == "failed" else ", ".join(codes) or "no issues"
        print(f"{name:34s} {d['status']:13s} {d['invoice_count']:3d}  {note}")
        print(f"{'':34s} {'':13s} {'':3s}  ({story.get(name, '')})")

    d = sess.get(f"{base}/api/documents/{ids['02_wrong_total.pdf']}").json()
    inv = d["invoices"][0]
    print("\n--- Manual correction on 02_wrong_total.pdf ---")
    good = round(inv["subtotal"] + inv["tax"], 2)
    print(f"total {inv['total']} -> {good}")
    fixed = sess.patch(f"{base}/api/invoices/{inv['id']}", json={"fields": {"total": str(good)}}).json()
    print("status after correction:", fixed["status"], "| issues:", [i["code"] for i in fixed["issues"] if i["severity"] != "info"] or "none")

    d = sess.get(f"{base}/api/documents/{ids['01_clean_digital_invoice.pdf']}").json()
    inv = d["invoices"][0]
    print("\n--- Structured JSON for 01_clean_digital_invoice.pdf ---")
    print(json.dumps({k: inv[k] for k in ("invoice_number", "invoice_date", "supplier_name", "customer_name", "subtotal", "tax", "total", "currency")}
                     | {"line_items": inv["line_items"][:2], "confidence": inv["confidence"]}, indent=2))

    print("\n--- Search ---")
    sup = inv["supplier_name"]
    for mode, q in (("keyword", sup.split()[0]), ("semantic", f"bills from vendor {sup.split()[0]}")):
        res = sess.get(f"{base}/api/search", params={"q": q, "mode": mode}).json()
        print(f"{mode:8s} {q!r}: {res['total']} result(s) -> {[x['document']['filename'] for x in res['results'][:3]]}")

    if srv and a.serve:
        print(f"\nOpen {base} in your browser (UI is served if frontend/dist is built). Ctrl+C to stop.")
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
    if srv:
        srv.__exit__(None, None, None)


if __name__ == "__main__":
    main()

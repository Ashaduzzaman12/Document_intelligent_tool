"""Synthetic *labeled* invoice dataset generator.

Produces files in every supported format together with ground-truth labels so extraction
accuracy can be measured rather than guessed.  All values are randomly generated (seeded,
fully reproducible) - no real company or personal data.

    python -m eval.generate_dataset --out eval/dataset --n 90 --seed 7 [--stress-pages 1000]

Output:  <out>/files/*   and   <out>/labels.json
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import random
import shutil
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import cv2
import numpy as np
import openpyxl
import pypdfium2 as pdfium
from PIL import Image
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

SUPPLIERS = ["Northwind Traders Ltd", "Bluebird Office Supplies", "Apex Logistics Co", "Greenfield Foods Inc",
             "Orion Electronics LLC", "Delta Printing Works", "Summit Hardware Ltd", "Harbor Freight Services",
             "Kestrel Consulting Group", "Lumen Lighting Co", "Riverside Packaging Ltd", "Cobalt Software Inc",
             "Maple Leaf Stationers", "Pioneer Chemicals Ltd", "Sterling Textile Mills", "Vertex Cleaning Services"]
CUSTOMERS = ["Acme Retail Corp", "Zenith Manufacturing Ltd", "Falcon Hotels Inc", "Sunrise Trading Co",
             "Metro Clinics LLC", "Quantum Labs Ltd", "Evergreen Schools Trust", "Coastal Builders Ltd",
             "Redwood Cafe Group", "Nimbus Airways Ltd", "Polar Cold Storage Co", "Atlas Mining Corp"]
ITEMS = ["A4 Copy Paper (ream)", "Laser Toner Cartridge", "Ethernet Cable 10m", "Desk Lamp LED", "Standing Desk Frame",
         "Consulting Hours", "Freight Charge - Pallet", "Cleaning Service (monthly)", "Network Switch 24-port",
         "Packaging Tape Roll", "Safety Gloves (box)", "Industrial Solvent 5L", "Cotton Fabric (metre)",
         "Software License (annual)", "Printer Maintenance Visit", "Steel Bolts M8 (pack)", "Whiteboard Markers",
         "Cold Storage Rental", "Wireless Mouse", "Monitor Stand"]
CURRENCIES = [("USD", "$"), ("USD", "USD "), ("EUR", "EUR "), ("GBP", "GBP "), ("BDT", "BDT "), ("INR", "INR "),
              ("CAD", "CAD "), ("AUD", "AUD ")]
D2 = Decimal("0.01")


def q(x) -> float:
    return float(Decimal(str(x)).quantize(D2, rounding=ROUND_HALF_UP))


def fmt_money(v: float, sym: str, style: str) -> str:
    s = f"{v:,.2f}"
    if style == "eu":
        s = s.replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{sym}{s}"


def fmt_date(d: dt.date, style: str) -> str:
    return {
        "iso": d.isoformat(),
        "dmy": d.strftime("%d/%m/%Y") if d.day > 12 else d.strftime("%d %b %Y"),   # avoid ambiguous numeric dates
        "long": d.strftime("%B %d, %Y").replace(" 0", " "),
        "short": d.strftime("%d %b %Y"),
    }[style]


# ----------------------------------------------------------------------------- invoice model
def make_invoice(rng: random.Random, used: set, force: dict | None = None) -> dict:
    force = force or {}
    while True:
        prefix = rng.choice(["INV", "INV-", "BL/", "SI-", "#"])
        num = f"{prefix}{rng.choice(['2024', '2025', ''])}{rng.randint(100, 99999)}"
        if num not in used:
            used.add(num)
            break
    cur, sym = rng.choice(CURRENCIES)
    supplier, customer = rng.sample(SUPPLIERS, 1)[0], rng.choice(CUSTOMERS)
    date = dt.date(2024, 1, 1) + dt.timedelta(days=rng.randint(0, 700))
    n_items = force.get("n_items") or rng.choice([1, 2, 3, 3, 4, 5, 6])
    items = []
    for desc in rng.sample(ITEMS, n_items):
        qty = rng.choice([1, 1, 2, 3, 5, 10, 12])
        unit = q(rng.choice([4.5, 12.99, 25, 49.9, 120, 7.25, 310.4, 15.75, 89, 2.2]))
        items.append({"description": desc, "quantity": float(qty), "unit_price": unit, "amount": q(qty * unit)})
    subtotal = q(sum(i["amount"] for i in items))
    rate = rng.choice([0, 5, 7.5, 10, 15, 20])
    tax = q(subtotal * rate / 100)
    return {
        "invoice_number": num, "invoice_date": date.isoformat(), "supplier_name": supplier,
        "customer_name": customer, "subtotal": subtotal, "tax": tax, "total": q(subtotal + tax),
        "currency": cur, "line_items": items, "_sym": sym, "_rate": rate,
    }


def public(inv: dict) -> dict:
    return {k: v for k, v in inv.items() if not k.startswith("_")}


# ----------------------------------------------------------------------------- PDF rendering
def draw_invoice(c: canvas.Canvas, inv: dict, layout: str, dstyle: str, mstyle: str,
                 hide: set[str], extra_note: str | None = None) -> None:
    W, H = A4
    sym = inv["_sym"]
    money = lambda v: fmt_money(v, sym, mstyle)  # noqa: E731
    date_txt = fmt_date(dt.date.fromisoformat(inv["invoice_date"]), dstyle)
    items = inv["line_items"]
    y = H - 60

    def line(text, x=50, size=10, bold=False, dy=15):
        nonlocal y
        c.setFont("Helvetica-Bold" if bold else "Helvetica", size)
        c.drawString(x, y, text)
        y -= dy

    def new_page_if_needed(min_y=120):
        nonlocal y
        if y < min_y:
            c.showPage()
            y = H - 60

    if layout == "A":
        line(inv["supplier_name"], size=16, bold=True, dy=22)
        line("123 Market Street, Springfield", size=9)
        line("INVOICE", size=20, bold=True, dy=30)
        if "invoice_number" not in hide:
            line(f"Invoice No: {inv['invoice_number']}")
        if "invoice_date" not in hide:
            line(f"Date: {date_txt}")
        y -= 8
        if "customer_name" not in hide:
            line("Bill To:", bold=True)
            line(inv["customer_name"], dy=20)
        else:
            y -= 35
        line("Description", bold=True, dy=0)
        c.drawString(300, y, "Qty"); c.drawString(360, y, "Unit Price"); c.drawString(460, y, "Amount")
        y -= 16
        for it in items:
            new_page_if_needed()
            c.setFont("Helvetica", 10)
            c.drawString(50, y, it["description"])
            c.drawString(300, y, f"{it['quantity']:g}")
            c.drawString(360, y, money(it["unit_price"]))
            c.drawString(460, y, money(it["amount"]))
            y -= 15
        y -= 10
        new_page_if_needed(160)
        c.drawString(360, y, "Subtotal:"); c.drawString(460, y, money(inv["subtotal"])); y -= 15
        if "tax" not in hide:
            c.drawString(360, y, f"Tax ({inv['_rate']:g}%):"); c.drawString(460, y, money(inv["tax"])); y -= 15
        c.setFont("Helvetica-Bold", 11)
        c.drawString(360, y, "Total:"); c.drawString(460, y, money(inv["total"])); y -= 20
        if inv["currency"] != "USD" or sym.strip() != "$":
            c.setFont("Helvetica", 9); c.drawString(50, y, f"All amounts in {inv['currency']}")
    elif layout == "B":
        line("TAX INVOICE", size=18, bold=True, dy=28)
        if "invoice_number" not in hide:
            line(f"Invoice #: {inv['invoice_number']}")
        if "invoice_date" not in hide:
            line(f"Invoice Date: {date_txt}")
        line(f"Sold By: {inv['supplier_name']}")
        if "customer_name" not in hide:
            line(f"Customer: {inv['customer_name']}")
        line(f"Currency: {inv['currency']}", dy=25)
        c.setFont("Helvetica-Bold", 10)
        c.drawString(50, y, "Item"); c.drawString(320, y, "Qty"); c.drawString(380, y, "Rate"); c.drawString(470, y, "Total")
        y -= 16
        for it in items:
            new_page_if_needed()
            c.setFont("Helvetica", 10)
            c.drawString(50, y, it["description"]); c.drawString(320, y, f"{it['quantity']:g}")
            c.drawString(380, y, money(it["unit_price"])); c.drawString(470, y, money(it["amount"]))
            y -= 15
        y -= 10
        new_page_if_needed(140)
        c.drawString(380, y, "Sub Total"); c.drawString(470, y, money(inv["subtotal"])); y -= 15
        if "tax" not in hide:
            c.drawString(380, y, f"VAT {inv['_rate']:g}%"); c.drawString(470, y, money(inv["tax"])); y -= 15
        c.setFont("Helvetica-Bold", 11)
        c.drawString(380, y, "Grand Total"); c.drawString(470, y, money(inv["total"]))
    else:  # "C": narrow receipt style
        line(inv["supplier_name"].upper(), size=13, bold=True, dy=20)
        if "invoice_number" not in hide:
            line(f"Receipt/Invoice: {inv['invoice_number']}")
        if "invoice_date" not in hide:
            line(f"Date: {date_txt}")
        if "customer_name" not in hide:
            line(f"Billed to: {inv['customer_name']}")
        line("-" * 70, dy=14)
        for it in items:
            new_page_if_needed()
            line(f"{it['quantity']:g} x {it['description']} @ {money(it['unit_price'])}   {money(it['amount'])}")
        line("-" * 70, dy=14)
        line(f"Subtotal    {money(inv['subtotal'])}")
        if "tax" not in hide:
            line(f"GST ({inv['_rate']:g}%)    {money(inv['tax'])}")
        line(f"Total Due   {money(inv['total'])}", bold=True)
        line(f"Currency: {inv['currency']}", size=9)
    if extra_note:
        y -= 10
        line(extra_note, size=8)
    c.showPage()


def make_pdf(path: Path, invs: list[dict], layout: str, dstyle: str, mstyle: str, hide: set[str]) -> None:
    c = canvas.Canvas(str(path), pagesize=A4)
    for inv in invs:
        draw_invoice(c, inv, layout, dstyle, mstyle, hide)
    c.save()


# ----------------------------------------------------------------------------- degradations
def degrade(img: Image.Image, rng: random.Random, level: str) -> Image.Image:
    """Simulate scanning artefacts.  level: clean|mild|poor"""
    a = np.array(img.convert("L"))
    if level == "clean":
        return Image.fromarray(a)
    nrng = np.random.default_rng(rng.randint(0, 10**6))
    angle = rng.uniform(-1.5, 1.5) if level == "mild" else rng.uniform(-3.5, 3.5)
    h, w = a.shape
    m = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    a = cv2.warpAffine(a, m, (w, h), borderValue=255)
    if level == "poor":
        a = cv2.resize(a, None, fx=0.55, fy=0.55, interpolation=cv2.INTER_AREA)   # low resolution
        a = cv2.GaussianBlur(a, (3, 3), 0)
    noise = nrng.normal(0, 6 if level == "mild" else 14, a.shape)
    a = np.clip(a.astype(np.float32) + noise, 0, 255)
    if level == "poor":
        a = 255 - (255 - a) * 0.75     # faded ink
    return Image.fromarray(a.astype(np.uint8))


def render_pdf_to_images(path: Path, dpi: int = 150) -> list[Image.Image]:
    pdf = pdfium.PdfDocument(str(path))
    out = [pdf[i].render(scale=dpi / 72, grayscale=True).to_pil() for i in range(len(pdf))]
    pdf.close()
    return out


# ----------------------------------------------------------------------------- spreadsheets
def write_xlsx_summary(path: Path, invs: list[dict], with_items_sheet: bool = True) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Invoices"
    ws.append(["Invoice No", "Invoice Date", "Supplier", "Customer", "Currency", "Subtotal", "Tax", "Total"])
    for i in invs:
        ws.append([i["invoice_number"], dt.date.fromisoformat(i["invoice_date"]), i["supplier_name"],
                   i["customer_name"], i["currency"], i["subtotal"], i["tax"], i["total"]])
    if with_items_sheet:
        w2 = wb.create_sheet("Line Items")
        w2.append(["Invoice No", "Description", "Qty", "Unit Price", "Amount"])
        for i in invs:
            for it in i["line_items"]:
                w2.append([i["invoice_number"], it["description"], it["quantity"], it["unit_price"], it["amount"]])
    wb.create_sheet("Notes").append(["Generated test workbook"])
    wb.save(path)


def write_xlsx_form(path: Path, inv: dict) -> None:
    """One invoice laid out like a printed form (key/value cells + item table)."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Invoice"
    ws["A1"] = inv["supplier_name"]
    ws["A3"] = "Invoice Number"; ws["B3"] = inv["invoice_number"]
    ws["A4"] = "Invoice Date"; ws["B4"] = dt.date.fromisoformat(inv["invoice_date"])
    ws["A5"] = "Customer"; ws["B5"] = inv["customer_name"]
    ws["A6"] = "Currency"; ws["B6"] = inv["currency"]
    ws.append([])
    ws.append(["Description", "Quantity", "Unit Price", "Amount"])
    for it in inv["line_items"]:
        ws.append([it["description"], it["quantity"], it["unit_price"], it["amount"]])
    ws.append([])
    ws.append(["", "", "Subtotal", inv["subtotal"]])
    ws.append(["", "", "Tax", inv["tax"]])
    ws.append(["", "", "Total", inv["total"]])
    wb.save(path)


def write_csv_flat(path: Path, invs: list[dict], delimiter: str = ",") -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter=delimiter)
        w.writerow(["invoice_number", "invoice_date", "supplier_name", "customer_name", "currency",
                    "description", "quantity", "unit_price", "line_amount", "subtotal", "tax", "total"])
        for i in invs:
            for it in i["line_items"]:
                w.writerow([i["invoice_number"], i["invoice_date"], i["supplier_name"], i["customer_name"],
                            i["currency"], it["description"], it["quantity"], it["unit_price"], it["amount"],
                            i["subtotal"], i["tax"], i["total"]])


# ----------------------------------------------------------------------------- orchestration
def generate(out: Path, n: int, seed: int, stress_pages: int = 0) -> dict:
    rng = random.Random(seed)
    if out.exists():
        shutil.rmtree(out)
    files_dir = out / "files"
    files_dir.mkdir(parents=True)
    used: set = set()
    labels: dict = {}
    cross: list = []
    seq = 0

    def add(name: str, kind: str, invs: list[dict], flags: list[str] | None = None, **extra) -> Path:
        labels[name] = {"kind": kind, "invoices": [public(i) for i in invs],
                        "expected_flags": flags or [], **extra}
        return files_dir / name

    def nxt() -> str:
        nonlocal seq
        seq += 1
        return f"{seq:03d}"

    plan = (["digital_pdf"] * 28 + ["scan_pdf"] * 12 + ["image"] * 14 + ["xlsx_summary"] * 6 + ["xlsx_form"] * 4
            + ["csv"] * 6 + ["multi_invoice_pdf"] * 3 + ["multi_page_pdf"] * 3 + ["math_error"] * 5
            + ["missing_field"] * 5 + ["duplicate"] * 3 + ["cross_pair"] * 4 + ["corrupt"] * 6)
    scale = n / len(plan)
    rng.shuffle(plan)
    plan = plan[: max(1, int(len(plan) * min(scale, 1.0)))] if scale < 1 else plan

    for kind in plan:
        layout, dstyle = rng.choice("ABC"), rng.choice(["iso", "dmy", "long", "short"])
        mstyle = "us"
        if kind == "digital_pdf":
            inv = make_invoice(rng, used)
            if inv["currency"] == "EUR" and rng.random() < 0.5:
                mstyle = "eu"
            p = add(f"{nxt()}_digital_{layout}.pdf", kind, [inv], mstyle=mstyle)
            make_pdf(p, [inv], layout, dstyle, mstyle, set())
        elif kind in ("scan_pdf", "image"):
            inv = make_invoice(rng, used)
            level = rng.choice(["clean", "mild", "mild", "poor"])
            tmp = files_dir / "_tmp.pdf"
            make_pdf(tmp, [inv], layout, dstyle, mstyle, set())
            img = degrade(render_pdf_to_images(tmp)[0], rng, level)
            tmp.unlink()
            if kind == "scan_pdf":
                p = add(f"{nxt()}_scan_{level}.pdf", kind, [inv], quality=level)
                img.convert("RGB").save(p, "PDF", resolution=150)
            else:
                ext = rng.choice(["jpg", "png", "tiff"])
                p = add(f"{nxt()}_image_{level}.{ext}", kind, [inv], quality=level)
                if ext == "jpg":
                    img.convert("RGB").save(p, "JPEG", quality=70 if level == "poor" else 88)
                elif ext == "png":
                    img.save(p, "PNG")
                else:
                    img.save(p, "TIFF", compression="tiff_lzw")
        elif kind == "multi_invoice_pdf":
            invs = [make_invoice(rng, used) for _ in range(rng.choice([2, 3, 4]))]
            p = add(f"{nxt()}_multi_{layout}.pdf", kind, invs)
            make_pdf(p, invs, layout, dstyle, mstyle, set())
        elif kind == "multi_page_pdf":
            inv = make_invoice(rng, used, {"n_items": 3})
            base = rng.sample(ITEMS, 1)
            while len(inv["line_items"]) < 45:       # long invoice spanning pages
                desc = f"{rng.choice(ITEMS)} #{len(inv['line_items'])}"
                qty, unit = rng.choice([1, 2, 4]), q(rng.choice([5, 9.5, 14.25, 33]))
                inv["line_items"].append({"description": desc, "quantity": float(qty), "unit_price": unit,
                                          "amount": q(qty * unit)})
            inv["subtotal"] = q(sum(i["amount"] for i in inv["line_items"]))
            inv["tax"] = q(inv["subtotal"] * inv["_rate"] / 100)
            inv["total"] = q(inv["subtotal"] + inv["tax"])
            p = add(f"{nxt()}_multipage_{layout}.pdf", kind, [inv])
            make_pdf(p, [inv], layout, dstyle, mstyle, set())
        elif kind == "xlsx_summary":
            invs = [make_invoice(rng, used) for _ in range(rng.choice([3, 5, 8]))]
            p = add(f"{nxt()}_summary.xlsx", kind, invs)
            write_xlsx_summary(p, invs)
        elif kind == "xlsx_form":
            inv = make_invoice(rng, used)
            p = add(f"{nxt()}_form.xlsx", kind, [inv])
            write_xlsx_form(p, inv)
        elif kind == "csv":
            invs = [make_invoice(rng, used) for _ in range(rng.choice([2, 4, 6]))]
            delim = rng.choice([",", ";", "\t"])
            p = add(f"{nxt()}_flat.csv", kind, invs, delimiter=delim)
            write_csv_flat(p, invs, delim)
        elif kind == "math_error":
            inv = make_invoice(rng, used, {"n_items": 3})
            how = rng.choice(["total", "line"])
            if how == "total":
                inv["total"] = q(inv["total"] + rng.choice([10, 25.5, 100, -40]))
                flags = ["TOTAL_MISMATCH"]
            else:
                inv["line_items"][0]["amount"] = q(inv["line_items"][0]["amount"] + 17.5)
                flags = ["LINE_AMOUNT_MISMATCH", "SUBTOTAL_MISMATCH"]
            p = add(f"{nxt()}_matherror_{how}.pdf", kind, [inv], flags)
            make_pdf(p, [inv], layout, dstyle, mstyle, set())
        elif kind == "missing_field":
            inv = make_invoice(rng, used)
            miss = rng.choice(["customer_name", "invoice_date", "invoice_number"])
            truth = dict(inv); truth[miss] = None
            flags = {"customer_name": ["MISSING_FIELD"], "invoice_date": ["MISSING_FIELD"],
                     "invoice_number": ["MISSING_FIELD"]}[miss]
            p = add(f"{nxt()}_missing_{miss}.pdf", kind, [truth], flags, missing=miss)
            make_pdf(p, [inv], layout, dstyle, mstyle, {miss})
        elif kind == "duplicate":
            inv = make_invoice(rng, used)
            p1 = add(f"{nxt()}_dup_a.pdf", "duplicate_original", [inv])
            make_pdf(p1, [inv], layout, dstyle, mstyle, set())
            p2 = add(f"{nxt()}_dup_b.pdf", "duplicate_copy", [inv], ["DUPLICATE_INVOICE"],
                     duplicate_of=p1.name)
            make_pdf(p2, [inv], rng.choice("ABC"), dstyle, mstyle, set())     # same data, other layout
        elif kind == "cross_pair":
            inv = make_invoice(rng, used)
            mismatch = rng.random() < 0.5
            p1 = add(f"{nxt()}_pair_pdf.pdf", "cross_pdf", [inv])
            make_pdf(p1, [inv], layout, dstyle, mstyle, set())
            x = json.loads(json.dumps(inv))
            if mismatch:
                x["total"] = q(x["total"] + 33.0)
                x["tax"] = q(x["tax"] + 33.0)
            p2 = add(f"{nxt()}_pair_sheet.xlsx", "cross_xlsx", [x])
            write_xlsx_form(p2, x)
            cross.append({"files": [p1.name, p2.name], "invoice_number": inv["invoice_number"],
                          "expected": "mismatch" if mismatch else "match"})
        elif kind == "corrupt":
            sub = rng.choice(["truncated_pdf", "empty_pdf", "garbage_pdf", "garbage_xlsx", "truncated_png", "blank_image"])
            if sub == "truncated_pdf":
                inv = make_invoice(rng, used)
                tmp = files_dir / "_t.pdf"
                make_pdf(tmp, [inv], layout, dstyle, mstyle, set())
                data = tmp.read_bytes(); tmp.unlink()
                p = add(f"{nxt()}_corrupt_truncated.pdf", "corrupt", [], expect_fail=True)
                p.write_bytes(data[: len(data) // 3])
            elif sub == "empty_pdf":
                p = add(f"{nxt()}_corrupt_empty.pdf", "corrupt", [], expect_fail=True); p.write_bytes(b"")
            elif sub == "garbage_pdf":
                p = add(f"{nxt()}_corrupt_garbage.pdf", "corrupt", [], expect_fail=True)
                p.write_bytes(bytes(rng.getrandbits(8) for _ in range(2048)))
            elif sub == "garbage_xlsx":
                p = add(f"{nxt()}_corrupt_garbage.xlsx", "corrupt", [], expect_fail=True)
                p.write_bytes(b"PK\x03\x04" + bytes(rng.getrandbits(8) for _ in range(1500)))
            elif sub == "truncated_png":
                tmp = Image.new("L", (600, 400), 255)
                buf = io.BytesIO(); tmp.save(buf, "PNG")
                p = add(f"{nxt()}_corrupt_trunc.png", "corrupt", [], expect_fail=True)
                p.write_bytes(buf.getvalue()[:60])
            else:
                p = add(f"{nxt()}_corrupt_blank.png", "corrupt", [], expect_fail=True)
                Image.new("L", (800, 600), 255).save(p, "PNG")

    # stress test: one very large digital PDF (many invoices)
    if stress_pages:
        c = canvas.Canvas(str(files_dir / "stress_big.pdf"), pagesize=A4)
        srng = random.Random(seed + 1)
        stress_invs = []
        for _ in range(stress_pages):
            inv = make_invoice(srng, used, {"n_items": 3})
            stress_invs.append(inv)
            draw_invoice(c, inv, srng.choice("ABC"), "short", "us", set())
        c.save()
        labels["stress_big.pdf"] = {"kind": "stress", "invoices": [public(i) for i in stress_invs],
                                    "expected_flags": [], "pages": stress_pages}

    (out / "labels.json").write_text(json.dumps({"files": labels, "cross_checks": cross}, indent=1))
    return {"files": len(labels), "cross_checks": len(cross)}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="eval/dataset")
    ap.add_argument("--n", type=int, default=90)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--stress-pages", type=int, default=0)
    a = ap.parse_args()
    print(generate(Path(a.out), a.n, a.seed, a.stress_pages))

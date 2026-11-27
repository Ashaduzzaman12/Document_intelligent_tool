"""Document processing: digital PDFs, OCR, images, spreadsheets and failure scenarios."""
import io
import zipfile

import openpyxl
import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter

from app.processing import ProcessingError, process_file
from app.processing.detect import detect_file_type
from app.processing import ocr as ocr_mod


# ---------------------------------------------------------------- digital PDF
def test_digital_pdf_text_layer_no_ocr(settings, digital_pdf):
    p, inv = digital_pdf()
    c = process_file(p, settings)
    assert c.file_type == "pdf" and len(c.pages) == 1
    assert c.pages[0].method == "text" and c.ocr_pages == 0
    assert inv["invoice_number"] in c.full_text and inv["supplier_name"] in c.full_text


def test_multi_page_pdf_keeps_page_order(settings, digital_pdf, make_inv):
    invs = [make_inv() for _ in range(5)]
    p, _ = digital_pdf(invs)
    c = process_file(p, settings)
    assert [pg.page_no for pg in c.pages] == [1, 2, 3, 4, 5]
    for pg, inv in zip(c.pages, invs):
        assert inv["invoice_number"] in pg.text


def test_progress_callback_reports_pages(settings, digital_pdf, make_inv):
    p, _ = digital_pdf([make_inv() for _ in range(3)])
    seen = []
    process_file(p, settings, progress=lambda d, t, stage: seen.append((d, t, stage)))
    assert seen and seen[-1][0] == seen[-1][1] == 3


def test_pdf_page_limit_enforced(settings, digital_pdf, make_inv):
    p, _ = digital_pdf([make_inv() for _ in range(3)])
    settings.max_pdf_pages = 2
    with pytest.raises(ProcessingError) as e:
        process_file(p, settings)
    assert e.value.code == "too_many_pages"


# ---------------------------------------------------------------- OCR
@pytest.mark.parametrize("ext", ["png", "jpg", "tiff"])
def test_image_ocr_reads_invoice(settings, scanned, ext):
    p, inv = scanned(ext=ext, level="mild")
    c = process_file(p, settings)
    assert c.pages[0].method == "ocr" and c.pages[0].ocr_confidence > 70
    digits = "".join(ch for ch in inv["invoice_number"] if ch.isdigit())      # letters like I/1, O/0 may be confused by OCR
    assert digits in "".join(ch for ch in c.full_text if ch.isalnum())


def test_scanned_pdf_falls_back_to_ocr(settings, scanned):
    p, inv = scanned(ext="pdf", level="mild")
    c = process_file(p, settings)
    assert c.pages[0].method == "ocr" and c.ocr_pages == 1
    assert inv["supplier_name"].split()[0].lower() in c.full_text.lower()


def test_mixed_pdf_uses_text_and_ocr_per_page(settings, tmp_path, digital_pdf, scanned):
    pd, _ = digital_pdf(name="d.pdf")
    ps, _ = scanned(ext="pdf")
    w = PdfWriter()
    for f in (pd, ps):
        for pg in PdfReader(str(f)).pages:
            w.add_page(pg)
    out = tmp_path / "mixed.pdf"
    w.write(str(out))
    c = process_file(out, settings)
    assert [pg.method for pg in c.pages] == ["text", "ocr"]


def test_multi_frame_tiff_every_frame_ocrd(settings, tmp_path, scanned, make_inv):
    (p1, _), (p2, _) = scanned(ext="png"), scanned(ext="png", inv=make_inv())
    a, b = Image.open(p1), Image.open(p2)
    out = tmp_path / "multi.tif"
    a.save(out, save_all=True, append_images=[b], compression="tiff_lzw")
    c = process_file(out, settings)
    assert c.file_type == "tiff" and len(c.pages) == 2 and all(pg.method == "ocr" for pg in c.pages)


def test_skew_estimation_corrects_rotation():
    import numpy as np, cv2
    img = np.full((600, 800), 255, np.uint8)
    for y in range(80, 520, 40):
        cv2.putText(img, "INVOICE LINE ITEM 12345", (60, y), cv2.FONT_HERSHEY_SIMPLEX, 1.0, 0, 2)
    m = cv2.getRotationMatrix2D((400, 300), 3.0, 1.0)
    rot = cv2.warpAffine(img, m, (800, 600), borderValue=255)
    inv = cv2.threshold(rot, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]
    assert abs(abs(ocr_mod.estimate_skew(inv)) - 3.0) < 0.8
    assert ocr_mod.estimate_skew(cv2.threshold(img, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]) == 0.0


def test_blank_image_reports_no_text(settings, tmp_path):
    p = tmp_path / "blank.png"
    Image.new("L", (800, 600), 255).save(p)
    with pytest.raises(ProcessingError) as e:
        process_file(p, settings)
    assert e.value.code == "no_text"


def test_poor_quality_scan_still_processed_with_low_confidence(settings, scanned):
    p, _ = scanned(ext="jpg", level="poor")
    c = process_file(p, settings)
    assert c.pages[0].ocr_confidence is not None and c.pages[0].ocr_confidence < 90


# ---------------------------------------------------------------- spreadsheets
def test_xlsx_multiple_sheets_parsed(settings, xlsx_summary):
    p, invs = xlsx_summary(3)
    c = process_file(p, settings)
    assert c.is_spreadsheet and c.file_type == "xlsx"
    assert [pg.label for pg in c.pages] == ["Invoices", "Line Items", "Notes"]
    assert c.pages[0].table[0][0] == "Invoice No" and len(c.pages[0].table) == 4
    assert invs[0]["invoice_number"] in c.pages[0].text


def test_xlsx_empty_sheets_skipped_and_empty_workbook_rejected(settings, tmp_path):
    wb = openpyxl.Workbook(); wb.active.title = "Empty"; p = tmp_path / "e.xlsx"; wb.save(p)
    with pytest.raises(ProcessingError) as e:
        process_file(p, settings)
    assert e.value.code == "empty_document"
    wb = openpyxl.Workbook(); wb.active.title = "A"; wb.create_sheet("B")["A1"] = "x"; q = tmp_path / "f.xlsx"; wb.save(q)
    c = process_file(q, settings)
    assert [pg.label for pg in c.pages] == ["B"] and any("empty" in w for w in c.warnings)


def test_xlsx_hidden_sheet_flagged(settings, tmp_path):
    wb = openpyxl.Workbook(); wb.active["A1"] = "visible"; h = wb.create_sheet("hid"); h["A1"] = "secret"; h.sheet_state = "hidden"
    p = tmp_path / "h.xlsx"; wb.save(p)
    c = process_file(p, settings)
    assert len(c.pages) == 2 and any("hidden" in w for w in c.warnings)


def test_legacy_xls_parsed(settings, tmp_path):
    import shutil, subprocess
    src = tmp_path / "src.xlsx"
    wb = openpyxl.Workbook(); wb.active.append(["Invoice No", "Total"]); wb.active.append(["A1", 5.5]); wb.save(src)
    if not shutil.which("soffice"):
        pytest.skip("LibreOffice not available to create .xls")
    subprocess.run(["soffice", "--headless", "--convert-to", "xls", "--outdir", str(tmp_path), str(src)],
                   capture_output=True, timeout=120)
    xls = tmp_path / "src.xls"
    if not xls.exists():
        pytest.skip("xls conversion failed")
    c = process_file(xls, settings)
    assert c.file_type == "xls" and c.pages[0].table[1][0] == "A1"


@pytest.mark.parametrize("delim", [",", ";", "\t", "|"])
def test_csv_delimiter_sniffing(settings, tmp_path, delim):
    p = tmp_path / "d.csv"
    p.write_text(delim.join(["invoice_number", "total"]) + "\n" + delim.join(["INV1", "10.5"]) + "\n")
    c = process_file(p, settings)
    assert c.pages[0].table == [["invoice_number", "total"], ["INV1", "10.5"]]


@pytest.mark.parametrize("enc", ["utf-8-sig", "utf-16", "cp1252"])
def test_csv_encodings(settings, tmp_path, enc):
    p = tmp_path / "e.csv"
    p.write_bytes("supplier,total\nCafé Müller,10.5\n".encode(enc))
    c = process_file(p, settings)
    assert c.pages[0].table[1][0] == "Café Müller"


def test_csv_quoted_fields_with_commas_and_newlines(settings, tmp_path):
    p = tmp_path / "q.csv"
    p.write_text('a,b\n"Widget, large","line1\nline2"\n')
    c = process_file(p, settings)
    assert c.pages[0].table[1] == ["Widget, large", "line1\nline2"]


# ---------------------------------------------------------------- failure scenarios
def _err(settings, path):
    with pytest.raises(ProcessingError) as e:
        process_file(path, settings)
    return e.value.code


def test_empty_file(settings, tmp_path):
    p = tmp_path / "e.pdf"; p.write_bytes(b"")
    assert _err(settings, p) == "empty_file"


def test_garbage_with_pdf_extension(settings, tmp_path):
    p = tmp_path / "g.pdf"; p.write_bytes(bytes(range(256)) * 8)
    assert _err(settings, p) == "corrupt_file"


def test_truncated_pdf(settings, digital_pdf, tmp_path):
    src, _ = digital_pdf()
    p = tmp_path / "t.pdf"; p.write_bytes(src.read_bytes()[:200])
    assert _err(settings, p) == "corrupt_file"


def test_corrupt_xlsx_archive(settings, tmp_path):
    p = tmp_path / "c.xlsx"; p.write_bytes(b"PK\x03\x04" + b"\x01" * 800)
    assert _err(settings, p) == "corrupt_file"


def test_zip_that_is_not_a_workbook(settings, tmp_path):
    p = tmp_path / "z.xlsx"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("hello.txt", "hi")
    assert _err(settings, p) == "unsupported_type"


def test_truncated_png(settings, tmp_path):
    buf = io.BytesIO(); Image.new("L", (300, 300), 128).save(buf, "PNG")
    p = tmp_path / "t.png"; p.write_bytes(buf.getvalue()[:70])
    assert _err(settings, p) == "corrupt_file"


def test_wrong_extension_is_detected_by_content(settings, digital_pdf, tmp_path):
    src, inv = digital_pdf()
    p = tmp_path / "actually_pdf.png"; p.write_bytes(src.read_bytes())
    assert detect_file_type(p) == "pdf"
    assert inv["invoice_number"] in process_file(p, settings).full_text


def test_password_protected_pdf(settings, digital_pdf, tmp_path):
    src, _ = digital_pdf()
    w = PdfWriter(); [w.add_page(pg) for pg in PdfReader(str(src)).pages]; w.encrypt("secret")
    p = tmp_path / "enc.pdf"; w.write(str(p))
    assert _err(settings, p) == "pdf_encrypted"


def test_binary_data_as_csv_rejected(settings, tmp_path):
    p = tmp_path / "b.csv"; p.write_bytes(b"a,b\n\x00\x01\x02\xff\n")
    assert _err(settings, p) == "corrupt_file"


def test_unsupported_binary_type(settings, tmp_path):
    p = tmp_path / "x.bin"; p.write_bytes(b"\x7fELF" + bytes(300))
    assert _err(settings, p) == "unsupported_type"


def test_one_failing_ocr_page_does_not_fail_document(settings, tmp_path, digital_pdf, scanned, monkeypatch):
    ps, _ = scanned(ext="pdf")
    pd, _ = digital_pdf(name="d.pdf")
    w = PdfWriter()
    for f in (pd, ps):
        for pg in PdfReader(str(f)).pages:
            w.add_page(pg)
    out = tmp_path / "m.pdf"; w.write(str(out))
    from app.processing import pdf as pdfmod
    def boom(*a, **k): raise RuntimeError("tesseract exploded")
    monkeypatch.setattr(pdfmod, "ocr_image", boom)
    c = process_file(out, settings)
    assert [pg.method for pg in c.pages] == ["text", "none"] and any("OCR failed" in w for w in c.warnings)

"""PDF text extraction with per-page OCR fallback, parallel OCR, and corruption handling.

Strategy (per page):
  1. Read the embedded text layer (pypdfium2, very fast: ~1000 pages in a few seconds).
  2. If the layer is missing/too short, render the page and OCR it (scanned PDFs, image-only pages).
A page that fails does not fail the document: it is recorded with an error and the rest continue.
"""
from __future__ import annotations

import logging
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable

import pypdfium2 as pdfium

from ..config import Settings
from .ocr import ocr_image
from .types import DocumentContent, PageResult, ProcessingError

log = logging.getLogger("docintel.pdf")
ProgressCb = Callable[[int, int, str], None]


def _page_text(page) -> str:
    tp = page.get_textpage()
    try:
        txt = tp.get_text_bounded() or ""
    finally:
        tp.close()
    return txt.replace("\r\n", "\n").replace("\r", "\n").strip()


def _layout_texts(path: str, n_pages: int) -> list[str] | None:
    """Whole-document text via poppler `pdftotext -layout` (keeps table columns aligned).

    Returns one string per page, or None when poppler is unavailable / fails, in which case the
    caller falls back to pdfium's text layer.
    """
    exe = shutil.which("pdftotext")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "-layout", "-enc", "UTF-8", path, "-"], capture_output=True,
                             timeout=max(60, n_pages * 2), check=True).stdout.decode("utf-8", "replace")
    except Exception as e:      # noqa: BLE001
        log.warning("pdftotext failed (%s); falling back to pdfium", e)
        return None
    pages = out.split("\f")
    if pages and not pages[-1].strip():
        pages.pop()
    if len(pages) != n_pages:
        return None
    return [p.replace("\r", "").strip("\n") for p in pages]


def _ocr_page(path: str, idx: int, s: Settings) -> PageResult:
    # each OCR task opens its own handle: pdfium objects are not thread-safe
    pdf = pdfium.PdfDocument(path)
    try:
        page = pdf[idx]
        scale = s.ocr_dpi / 72.0
        bitmap = page.render(scale=scale, grayscale=True)
        img = bitmap.to_pil()
        res = ocr_image(img, lang=s.ocr_lang, psm=s.ocr_psm, low_conf=s.ocr_low_confidence)
        return PageResult(page_no=idx + 1, method="ocr", text=res.text, ocr_confidence=res.confidence)
    finally:
        pdf.close()


def process_pdf(path: str, s: Settings, progress: ProgressCb | None = None) -> DocumentContent:
    try:
        pdf = pdfium.PdfDocument(path)
    except pdfium.PdfiumError as e:
        msg = str(e)
        if "password" in msg.lower():
            raise ProcessingError("pdf_encrypted", "PDF is password protected")
        raise ProcessingError("corrupt_file", f"PDF could not be opened: {msg}")
    except Exception as e:
        raise ProcessingError("corrupt_file", f"PDF could not be opened: {e}")

    content = DocumentContent(file_type="pdf")
    try:
        n = len(pdf)
        if n == 0:
            raise ProcessingError("empty_document", "PDF has no pages")
        if n > s.max_pdf_pages:
            raise ProcessingError("too_many_pages", f"PDF has {n} pages (limit {s.max_pdf_pages})")

        pages: dict[int, PageResult] = {}
        need_ocr: list[int] = []
        layout = _layout_texts(path, n)
        for i in range(n):
            try:
                text = layout[i].strip() if layout is not None else _page_text(pdf[i])
            except Exception as e:
                text = ""
                content.warnings.append(f"page {i + 1}: text layer unreadable ({e})")
            if len(text) >= s.min_text_chars:
                pages[i] = PageResult(page_no=i + 1, method="text", text=text)
            else:
                need_ocr.append(i)
            if progress and i % 25 == 0:
                progress(i, n, "extract_text")
    finally:
        pdf.close()

    done = n - len(need_ocr)
    if progress:
        progress(done, n, "extract_text")

    if need_ocr:
        with ThreadPoolExecutor(max_workers=max(1, s.ocr_threads)) as ex:
            futs = {ex.submit(_ocr_page, path, i, s): i for i in need_ocr}
            for fut in as_completed(futs):
                i = futs[fut]
                try:
                    pages[i] = fut.result()
                except Exception as e:
                    log.warning("OCR failed for page %s: %s", i + 1, e)
                    pages[i] = PageResult(page_no=i + 1, method="none", error=f"ocr_failed: {e}")
                    content.warnings.append(f"page {i + 1}: OCR failed ({e})")
                done += 1
                if progress:
                    progress(done, n, "extract_text")

    content.pages = [pages[i] for i in sorted(pages)]
    failed = sum(1 for p in content.pages if p.method == "none")
    if failed == n:
        raise ProcessingError("ocr_failed", "No text could be extracted from any page", retryable=True)
    if not content.full_text.strip():
        raise ProcessingError("no_text", "Document contains no readable text")
    return content

"""Image (JPG/PNG/TIFF) processing: every frame of a multi-page TIFF is OCR'd."""
from __future__ import annotations

from typing import Callable

from PIL import Image, ImageSequence, UnidentifiedImageError

from ..config import Settings
from .ocr import ocr_image
from .types import DocumentContent, PageResult, ProcessingError

MAX_FRAMES = 500


def process_image(path: str, file_type: str, s: Settings,
                  progress: Callable[[int, int, str], None] | None = None) -> DocumentContent:
    try:
        img = Image.open(path)
        img.load() if getattr(img, "n_frames", 1) == 1 else None
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError, ValueError) as e:
        raise ProcessingError("corrupt_file", f"Image could not be decoded: {e}")

    content = DocumentContent(file_type=file_type)
    n = min(getattr(img, "n_frames", 1), MAX_FRAMES)
    if getattr(img, "n_frames", 1) > MAX_FRAMES:
        content.warnings.append(f"TIFF has {img.n_frames} frames; only first {MAX_FRAMES} processed")
    for i, frame in enumerate(ImageSequence.Iterator(img)):
        if i >= n:
            break
        try:
            res = ocr_image(frame.copy(), lang=s.ocr_lang, psm=s.ocr_psm, low_conf=s.ocr_low_confidence)
            content.pages.append(PageResult(page_no=i + 1, method="ocr", text=res.text,
                                            ocr_confidence=res.confidence))
        except Exception as e:
            content.pages.append(PageResult(page_no=i + 1, method="none", error=f"ocr_failed: {e}"))
            content.warnings.append(f"frame {i + 1}: OCR failed ({e})")
        if progress:
            progress(i + 1, n, "extract_text")
    if all(p.method == "none" for p in content.pages):
        raise ProcessingError("ocr_failed", "OCR failed on every frame", retryable=True)
    if not content.full_text.strip():
        raise ProcessingError("no_text", "No text could be recognised in the image")
    return content

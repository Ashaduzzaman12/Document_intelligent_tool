"""OCR with image pre-processing (grayscale, upscale, denoise, deskew, adaptive threshold).

Tesseract is called through pytesseract.  Pre-processing is what lets poor scans survive;
every OCR result carries a mean word confidence which downstream code uses to lower field
confidence and to route documents to manual review.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

import cv2
import numpy as np
import pytesseract
from PIL import Image, ImageOps

log = logging.getLogger("docintel.ocr")

MIN_SIDE = 1400           # upscale small images so glyphs are >= ~20px tall
MAX_SIDE = 5000           # downscale absurdly large images to bound time/memory
Image.MAX_IMAGE_PIXELS = 200_000_000   # decompression-bomb guard (PIL raises above 2x this)


@dataclass
class OcrResult:
    text: str
    confidence: float          # 0..100 (mean word confidence); 0 if nothing recognised
    word_count: int
    rotated: int = 0
    deskew_angle: float = 0.0


def _to_gray(img: Image.Image) -> np.ndarray:
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        rgba = img.convert("RGBA")
        bg.paste(rgba, mask=rgba.split()[3])
        img = bg
    return np.array(img.convert("L"))


def _resize(gray: np.ndarray) -> np.ndarray:
    h, w = gray.shape
    side = max(h, w)
    if side < MIN_SIDE:
        s = MIN_SIDE / side
        return cv2.resize(gray, None, fx=s, fy=s, interpolation=cv2.INTER_CUBIC)
    if side > MAX_SIDE:
        s = MAX_SIDE / side
        return cv2.resize(gray, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    return gray


def estimate_skew(binary_inv: np.ndarray, limit: float = 6.0) -> float:
    """Estimate skew in degrees via projection-profile search (robust for text documents).

    Rotates a downsampled text mask over candidate angles and picks the one whose row
    histogram is most "peaky" (text lines aligned with the horizontal axis).
    """
    h, w = binary_inv.shape
    scale = 700.0 / max(h, w)
    small = cv2.resize(binary_inv, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) if scale < 1 else binary_inv
    if int(np.count_nonzero(small)) < 200:
        return 0.0
    sh, sw = small.shape

    def score(angle: float) -> float:
        m = cv2.getRotationMatrix2D((sw / 2, sh / 2), angle, 1.0)
        r = cv2.warpAffine(small, m, (sw, sh), flags=cv2.INTER_NEAREST)
        prof = r.sum(axis=1, dtype=np.float64)
        return float(np.sum(np.diff(prof) ** 2))

    coarse = np.arange(-limit, limit + 0.01, 0.5)
    best = max(coarse, key=score)
    fine = np.arange(best - 0.5, best + 0.51, 0.1)
    best = max(fine, key=score)
    if score(best) < score(0.0) * 1.03:      # no meaningful improvement -> leave alone
        return 0.0
    return float(best)


def _rotate(gray: np.ndarray, angle: float) -> np.ndarray:
    h, w = gray.shape
    m = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    return cv2.warpAffine(gray, m, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)


def preprocess(gray: np.ndarray, aggressive: bool = False) -> tuple[np.ndarray, float]:
    gray = _resize(gray)
    gray = cv2.fastNlMeansDenoising(gray, None, h=10 if aggressive else 6,
                                    templateWindowSize=7, searchWindowSize=21)
    inv = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]
    angle = estimate_skew(inv)
    if 0.3 < abs(angle) <= 15:
        gray = _rotate(gray, angle)
    else:
        angle = 0.0
    if aggressive:
        gray = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                     cv2.THRESH_BINARY, 41, 15)
    else:
        gray = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
    return gray, angle


def _run(gray: np.ndarray, lang: str, psm: int) -> OcrResult:
    cfg = f"--oem 1 --psm {psm} -c preserve_interword_spaces=1"
    data = pytesseract.image_to_data(Image.fromarray(gray), lang=lang, config=cfg,
                                     output_type=pytesseract.Output.DICT, timeout=120)
    words, confs = [], []
    lines: dict[tuple, list[tuple[int, str]]] = {}
    for i, t in enumerate(data["text"]):
        t = (t or "").strip()
        if not t:
            continue
        try:
            c = float(data["conf"][i])
        except (TypeError, ValueError):
            c = -1
        if c < 0:
            continue
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        lines.setdefault(key, []).append((data["left"][i], t))
        words.append(t)
        confs.append(c)
    text_lines = []
    for key in sorted(lines):
        ws = sorted(lines[key])
        text_lines.append(" ".join(w for _, w in ws))
    text = "\n".join(text_lines)
    conf = float(np.mean(confs)) if confs else 0.0
    return OcrResult(text=text, confidence=round(conf, 1), word_count=len(words))


def _orientation_fix(gray: np.ndarray) -> tuple[np.ndarray, int]:
    """Detect 90/180/270 rotation with tesseract OSD; returns (image, degrees_applied)."""
    try:
        small = gray
        h, w = gray.shape
        if max(h, w) > 2000:
            s = 2000 / max(h, w)
            small = cv2.resize(gray, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
        osd = pytesseract.image_to_osd(Image.fromarray(small), config="--psm 0", timeout=30)
        m = re.search(r"Rotate:\s+(\d+)", osd)
        c = re.search(r"Orientation confidence:\s+([\d.]+)", osd)
        if m and int(m[1]) in (90, 180, 270) and c and float(c[1]) >= 2.0:
            rot = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}
            return cv2.rotate(gray, rot[int(m[1])]), int(m[1])
    except Exception:    # OSD fails on sparse pages; that is fine
        pass
    return gray, 0


def _enhance(gray: np.ndarray, side: int = 2000) -> np.ndarray:
    """Upscale (cubic) to a working size and correct skew, but keep gray levels: tesseract's own
    binarisation beats global thresholding on faded / low-resolution scans (measured: see docs/EVALUATION.md)."""
    h, w = gray.shape
    s_ = side / max(h, w)
    if abs(s_ - 1) > 0.05:
        gray = cv2.resize(gray, None, fx=s_, fy=s_, interpolation=cv2.INTER_CUBIC if s_ > 1 else cv2.INTER_AREA)
    inv = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]
    angle = estimate_skew(inv)
    if 0.3 < abs(angle) <= 15:
        gray = _rotate(gray, angle)
    else:
        angle = 0.0
    return gray, angle


def ocr_array(gray: np.ndarray, lang: str = "eng", psm: int = 6, low_conf: float = 60.0) -> OcrResult:
    """OCR a grayscale page.

    Pass 1: upscaled grayscale (+deskew).  If the result is weak, pass 2: denoise + adaptive
    binarisation, and (if still weak) an alternative page-segmentation mode.  The best-scoring
    result wins, where score = mean word confidence x min(1, words/25).
    """
    gray, rotated = _orientation_fix(_resize(gray))
    score = lambda r: r.confidence * min(1.0, r.word_count / 25)  # noqa: E731
    enh, angle = _enhance(gray)
    best = _run(enh, lang, psm)
    if best.confidence < low_conf + 15 or best.word_count < 20:
        prep, angle2 = preprocess(gray, aggressive=True)
        alt = _run(prep, lang, psm)
        if score(alt) > score(best):
            best, angle = alt, angle2
    if best.confidence < low_conf or best.word_count < 5:
        alt = _run(enh, lang, 4 if psm == 6 else 6)
        if score(alt) > score(best):
            best = alt
    best.rotated = rotated
    best.deskew_angle = round(angle, 2)
    return best


def ocr_image(img: Image.Image, lang: str = "eng", psm: int = 6, low_conf: float = 60.0) -> OcrResult:
    return ocr_array(_to_gray(img), lang=lang, psm=psm, low_conf=low_conf)

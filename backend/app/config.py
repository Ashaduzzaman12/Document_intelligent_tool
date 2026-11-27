"""Runtime configuration, read from environment variables (see .env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass
class Settings:
    # storage
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("DATA_DIR", "./data")).resolve())
    # upload limits
    max_upload_mb: int = field(default_factory=lambda: _int("MAX_UPLOAD_MB", 200))
    max_files_per_request: int = field(default_factory=lambda: _int("MAX_FILES_PER_REQUEST", 50))
    max_pdf_pages: int = field(default_factory=lambda: _int("MAX_PDF_PAGES", 3000))
    max_zip_uncompressed_mb: int = field(default_factory=lambda: _int("MAX_ZIP_UNCOMPRESSED_MB", 300))
    # OCR
    ocr_lang: str = field(default_factory=lambda: os.environ.get("OCR_LANG", "eng"))
    ocr_dpi: int = field(default_factory=lambda: _int("OCR_DPI", 200))
    ocr_threads: int = field(default_factory=lambda: _int("OCR_THREADS", min(4, os.cpu_count() or 2)))
    ocr_psm: int = field(default_factory=lambda: _int("OCR_PSM", 6))
    ocr_low_confidence: float = field(default_factory=lambda: _float("OCR_LOW_CONFIDENCE", 60.0))
    min_text_chars: int = field(default_factory=lambda: _int("MIN_TEXT_CHARS", 30))
    # queue / workers
    workers: int = field(default_factory=lambda: _int("WORKERS", 2))
    max_attempts: int = field(default_factory=lambda: _int("JOB_MAX_ATTEMPTS", 3))
    retry_backoff_s: float = field(default_factory=lambda: _float("JOB_RETRY_BACKOFF_S", 5.0))
    # extraction
    extractor_mode: str = field(default_factory=lambda: os.environ.get("EXTRACTOR_MODE", "hybrid"))  # rules|llm|hybrid
    anthropic_api_key: str = field(default_factory=lambda: os.environ.get("ANTHROPIC_API_KEY", ""))
    llm_model: str = field(default_factory=lambda: os.environ.get("LLM_MODEL", "claude-sonnet-5-5"))
    llm_timeout_s: float = field(default_factory=lambda: _float("LLM_TIMEOUT_S", 60.0))
    llm_max_chars: int = field(default_factory=lambda: _int("LLM_MAX_CHARS", 12000))
    review_confidence_threshold: float = field(default_factory=lambda: _float("REVIEW_CONFIDENCE", 0.6))
    # validation
    amount_tolerance: float = field(default_factory=lambda: _float("AMOUNT_TOLERANCE", 0.02))
    # UI (optional): serve the built React app from the API process
    frontend_dir: str = field(default_factory=lambda: os.environ.get(
        "FRONTEND_DIR", str(Path(__file__).resolve().parents[2] / "frontend" / "dist")))
    # security
    api_key: str = field(default_factory=lambda: os.environ.get("API_KEY", ""))
    cors_origins: str = field(default_factory=lambda: os.environ.get("CORS_ORIGINS", "http://localhost:3000"))
    upload_rate_per_min: int = field(default_factory=lambda: _int("UPLOAD_RATE_PER_MIN", 120))

    @property
    def upload_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "docintel.sqlite3"

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def llm_enabled(self) -> bool:
        return bool(self.anthropic_api_key) and self.extractor_mode in ("llm", "hybrid")

    def ensure_dirs(self) -> None:
        self.upload_dir.mkdir(parents=True, exist_ok=True)


ALLOWED_EXTENSIONS = {"pdf", "jpg", "jpeg", "png", "tif", "tiff", "xlsx", "xls", "csv"}

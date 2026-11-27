import datetime as dt
import random
from pathlib import Path

import pytest
from PIL import Image

from app.config import Settings
from app.db import Database
from eval.generate_dataset import (degrade, make_invoice, make_pdf, render_pdf_to_images, write_csv_flat,
                                   write_xlsx_form, write_xlsx_summary)


@pytest.fixture
def settings(tmp_path):
    s = Settings()
    s.data_dir = tmp_path / "data"
    s.ensure_dirs()
    s.workers = 1
    s.retry_backoff_s = 0.05
    return s


@pytest.fixture
def db(settings):
    d = Database(settings.db_path)
    d.init()
    return d


@pytest.fixture
def rng(request):
    # deterministic but distinct per test, so tests sharing a long-lived server never collide on invoice numbers
    import zlib
    return random.Random(zlib.crc32(request.node.nodeid.encode()))


@pytest.fixture
def make_inv(rng):
    used: set = set()
    def _mk(**force):
        inv = make_invoice(rng, used, force)
        return inv
    return _mk


@pytest.fixture
def digital_pdf(tmp_path, make_inv):
    def _mk(inv=None, layout="A", name="inv.pdf", dstyle="iso", hide=()):
        inv = inv or make_inv()
        p = tmp_path / name
        make_pdf(p, [inv] if not isinstance(inv, list) else inv, layout, dstyle, "us", set(hide))
        return p, inv
    return _mk


@pytest.fixture
def scanned(tmp_path, make_inv, rng):
    def _mk(ext="png", level="mild", inv=None, layout="A"):
        inv = inv or make_inv()
        tmp = tmp_path / "_t.pdf"
        make_pdf(tmp, [inv], layout, "iso", "us", set())
        img = degrade(render_pdf_to_images(tmp)[0], rng, level)
        p = tmp_path / f"scan.{ext}"
        if ext == "pdf":
            img.convert("RGB").save(p, "PDF", resolution=150)
        elif ext == "jpg":
            img.convert("RGB").save(p, "JPEG", quality=88)
        elif ext == "tiff":
            img.save(p, "TIFF")
        else:
            img.save(p, "PNG")
        return p, inv
    return _mk


@pytest.fixture
def xlsx_summary(tmp_path, make_inv):
    def _mk(n=3, name="s.xlsx"):
        invs = [make_inv() for _ in range(n)]
        p = tmp_path / name
        write_xlsx_summary(p, invs)
        return p, invs
    return _mk

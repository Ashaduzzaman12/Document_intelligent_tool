"""Measure OCR throughput on a multi-page scanned PDF (synthetic, mixed quality).

    python -m eval.bench_ocr [--pages 30]   ->  eval/results/ocr_bench.json
"""
import argparse
import json
import os
import random
import tempfile
import time
from pathlib import Path

from app.config import Settings
from app.processing import process_file
from eval.generate_dataset import degrade, make_invoice, make_pdf, render_pdf_to_images

ap = argparse.ArgumentParser()
ap.add_argument("--pages", type=int, default=30)
a = ap.parse_args()
rng, used = random.Random(5), set()
with tempfile.TemporaryDirectory() as d:
    d = Path(d)
    make_pdf(d / "t.pdf", [make_invoice(rng, used) for _ in range(a.pages)], "A", "iso", "us", set())
    imgs = [degrade(i, rng, rng.choice(["clean", "mild", "mild", "poor"])).convert("RGB") for i in render_pdf_to_images(d / "t.pdf")]
    imgs[0].save(d / "scan.pdf", "PDF", save_all=True, append_images=imgs[1:], resolution=150)
    s = Settings()
    out = {"pages": a.pages, "cpus": os.cpu_count(), "runs": []}
    for th in sorted({1, min(2, os.cpu_count() or 1), os.cpu_count() or 1}):
        s.ocr_threads = th
        t = time.time()
        c = process_file(d / "scan.pdf", s)
        sec = time.time() - t
        out["runs"].append({"ocr_threads": th, "seconds": round(sec, 1), "sec_per_page": round(sec / len(c.pages), 2),
                            "projected_minutes_for_1000_pages": round(sec / len(c.pages) * 1000 / 60, 1)})
Path("eval/results").mkdir(parents=True, exist_ok=True)
Path("eval/results/ocr_bench.json").write_text(json.dumps(out, indent=1))
print(json.dumps(out, indent=1))

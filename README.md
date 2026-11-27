# DocIntel — AI-Powered Document Intelligence System

Upload invoices, receipts, scans, photos, Excel and CSV files → get **structured, validated, searchable data**, with every doubtful record routed to a human.

| | |
|---|---|
| **Inputs** | PDF (digital + scanned, 1000+ pages), JPG, PNG, TIFF (multi-frame), XLSX, XLS, CSV |
| **Extracts** | invoice number, date, supplier, customer, subtotal, tax, total, currency, line items — as JSON, `null` when absent (never invented) |
| **Validates** | missing fields, bad numbers/dates, subtotal/tax/total/line-item arithmetic, duplicates, **PDF↔PDF and PDF↔Excel cross-verification** |
| **Serves** | REST API (async upload, status, results, search, corrections, reprocessing) + React UI |
| **Search** | SQLite FTS5 (BM25) keyword search + TF-IDF "semantic" search + structured filters |

* Recorded walkthrough: [`demo/walkthrough.mp4`](demo/walkthrough.mp4) (75 s, captioned, real app + real OCR)
* Measured results: [`docs/EVALUATION.md`](docs/EVALUATION.md) · tests: [`docs/TEST_RESULTS.md`](docs/TEST_RESULTS.md)
* Design: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) · [`docs/SCHEMA.md`](docs/SCHEMA.md) · [`docs/API.md`](docs/API.md)
* AI prompts & AI-assisted-development disclosure: [`docs/AI_DISCLOSURE.md`](docs/AI_DISCLOSURE.md)

![architecture](docs/diagrams/architecture.png)

## Quick start

Requirements: Python ≥ 3.10, Node ≥ 18, `tesseract-ocr` and `poppler-utils` (for `pdftotext`) on the PATH.

```bash
# 1. backend deps
cd backend && pip install -r requirements.txt

# 2. build the UI (React 19 + esbuild; output is served by the API itself)
cd ../frontend && npm install && node build.mjs

# 3. run API + workers + UI on one port
cd ../backend
# optional configuration: see .env.example (plain environment variables, e.g. `set -a; . ./.env; set +a`)
uvicorn app.main:app --port 8000
# open http://localhost:8000
```

Or with Docker: `docker compose up --build` (see *Verification status* below).

Everything works **offline** with no API key. Setting `ANTHROPIC_API_KEY` enables the optional LLM fallback for fields the rules could not read confidently.

### Try it with realistic test data

```bash
cd backend
python -m eval.generate_dataset --out eval/dataset --n 99 --seed 7 --stress-pages 1000
# then drag the files in eval/dataset/files/ into the UI (or POST them to /api/documents)
```

### Run the tests and the evaluation

```bash
cd backend && python -m pytest tests                 # 173 tests (unit + real-server API tests)
cd frontend && npm test                              # browser test (needs Playwright + Chromium)
cd backend && python -m eval.run_eval --workers 2    # labeled-dataset evaluation -> eval/results/results.json
python -m eval.bench_ocr && python -m eval.make_report   # regenerate docs/EVALUATION.md + TEST_RESULTS.md
```

## Run the demo (one command)

```bash
python demo/run_demo.py            # builds 17 sample documents, starts the app, processes them, prints results
python demo/run_demo.py --serve    # same, then keeps the app + UI running at http://localhost:8000
python demo/run_demo.py --url http://localhost:8000   # run against an already running server
```

The samples (in `demo/sample_documents/`, each described in its `README.txt`) cover a clean PDF, a wrong total,
missing fields, multi-invoice and multi-page PDFs, scans (clean / noisy / poor), an image-only PDF, Excel and CSV,
a duplicate, a PDF-vs-Excel mismatch and corrupt files. The script then shows a manual correction, structured JSON
and keyword/semantic search.

## How it works

1. **Upload** (`POST /api/documents`, many files): names sanitised, extension allow-listed, streamed to disk under a random name with a size cap and SHA-256; a job is queued; `202` returned immediately.
2. **Worker** claims the job atomically and runs the pipeline:
   * *Detect* the real type from magic bytes (a `.pdf` that is not a PDF fails cleanly; a PDF renamed `.png` still works).
   * *PDF*: text layer via `pdftotext -layout` (keeps table columns intact and is very fast). Pages without text are rendered and **OCR'd in parallel** (Tesseract, upscaling + deskew + orientation fix; retry with stronger preprocessing when confidence is low). Per-page OCR failures never fail the document.
   * *Images/TIFF*: OCR per frame. *XLSX/XLS/CSV*: streaming grid parser (all sheets, hidden/empty sheets, encodings, delimiters).
   * *Extract*: label-driven rules (text) / header-synonym mapper (spreadsheets: summary rows, flat exports, item sheets joined by invoice number, printed-form layouts). Multi-invoice PDFs are segmented; multi-page invoices merged. Every field carries a **confidence** and the **evidence snippet/cell** it came from.
   * *LLM fallback (optional)*: only for missing/low-confidence/arithmetically inconsistent fields; every returned value must be **verifiable in the source text** (strings present, amounts printed) or it is discarded — enforced in code, not just in the prompt.
   * *Validate*: completeness, numeric/date sanity, line-item and subtotal/tax/total arithmetic with rounding tolerance, OCR/confidence quality.
   * *Relate*: duplicates and cross-document reconciliation by invoice number, in the same DB transaction (race-free with parallel workers).
3. **Result**: document `completed` (all clean) or `needs_review`; each invoice `valid` / `needs_review` / `approved`, with machine-readable issue codes. Reviewers correct values in the UI (`PATCH`), which re-validates instantly and keeps an audit trail.

## Technology choices (and why they differ from the suggested stack)

| Suggested | Used | Reason |
|---|---|---|
| React/Next.js | **React 19 + esbuild** (no Next.js) | Next.js packages could not be installed in the offline build environment; a plain React SPA could be built *and browser-tested* here. The UI is framework-agnostic REST. |
| NestJS / Node | **Python (Starlette + uvicorn)** | OCR, PDF and spreadsheet tooling is Python-native; one language for pipeline + API. FastAPI was not installable offline; Starlette is its foundation and routes are thin. |
| PostgreSQL/MongoDB | **SQLite (WAL) + FTS5** | Zero-service setup; relational schema ports to PostgreSQL (see `docs/SCHEMA.md`). |
| Redis/BullMQ | **DB-backed durable queue**, worker threads or separate `python -m app.worker` processes | No Redis here. Gives atomic claim, retries with exponential backoff, crash recovery and audit history; the interface is 4 methods so Redis/Celery can replace it. |
| Vector database | **In-process TF-IDF vector index** (word + char n-grams, synonym expansion) | No embedding model/network offline. Single seam (`search.VectorIndex`) to plug in dense embeddings + pgvector/Qdrant. |
| pandas | native `openpyxl`/`xlrd`/`csv` grid parser | Needs cell positions and multi-table sheets, which dataframes obscure; streaming keeps memory flat. |
| LLM API | Anthropic Messages API over HTTPS, optional | Used only as a grounded fallback; rules handle the common case at zero cost/latency. |

## Security

API-key auth (`API_KEY`, constant-time compare), strict CORS allow-list, per-IP upload rate limit, size/count/page limits, extension allow-list + magic-byte sniffing, sanitised filenames and random storage names (no path traversal), decompression-bomb guards for images and workbooks, values always passed as bound SQL parameters, FTS queries sanitised, no stack traces in responses, security headers, UI renders search snippets without `innerHTML`, LLM output treated as untrusted data and grounded before use (prompt-injection text inside documents cannot add values that are not printed in the document; arithmetic validation is the second line of defence). For production: terminate TLS in front, run workers as an unprivileged user in a container, and add per-user auth.

## Scalability & reliability

* Stateless API; workers scale horizontally (threads per process, more processes, or more machines pointed at a shared PostgreSQL after porting).
* Jobs survive restarts; stale `running` jobs are re-queued; transient failures retry with backoff; permanent failures are recorded with an error code and can be reprocessed one-by-one or in bulk.
* Progress is persisted per stage/page; 1000-page documents are processed in bounded memory (per-page rendering, streaming sheet reads).
* Measured: 1000-page digital PDF → 1000 invoices in < 1 s; scanned pages ≈ 0.6 s/page/2 cores (see `docs/EVALUATION.md`).

## Limitations & verification status (please read)

* **Evaluation uses synthetic labeled data** (no real invoices were available). Digital/spreadsheet accuracy of ~100% is an upper bound because the rules were developed against the same layout families; real-world layout diversity will lower it and push more work to the LLM fallback.
* **The LLM path was tested only with a mocked transport** (no network/API key in the build sandbox): request construction, JSON parsing, grounding and merge logic are unit-tested, but it has never called the live API.
* Semantic search is TF-IDF-based, not neural embeddings.
* Handwriting, non-English OCR (install language packs; `OCR_LANG`), rotated-in-page text and complex nested tables are out of scope.
* **Not verified here:** the Dockerfile/compose build, PostgreSQL port, multi-host deployment. Verified: all 173 backend tests, the browser test, the separate-worker mode, the full evaluation and the walkthrough recording.
* Multi-currency totals are never converted; a lone `$` is read as USD with a visible note (confidence 0.7).

## Repository layout

```
backend/app/        config · db · pipeline · jobqueue · api · services · search
  processing/       detect · pdf · ocr · image · spreadsheet
  extraction/       rules · tabular · llm · prompts · normalize
  validation/       rules (per invoice) · relations (duplicates, cross-checks)
backend/tests/      173 tests (unit + real uvicorn server)
backend/eval/       dataset generator · run_eval · bench_ocr · make_report · results/
frontend/           React UI (src/), build.mjs, test/ (browser test + video recorder)
docs/               ARCHITECTURE · SCHEMA · API · EVALUATION · TEST_RESULTS · AI_DISCLOSURE · diagrams/
demo/               walkthrough.mp4 / .webm
```

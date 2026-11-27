"""HTTP layer (Starlette/ASGI, served by uvicorn).  Thin: validation + serialisation only.

Security controls
  * optional API-key auth (X-API-Key) for every /api route except /api/health
  * upload size / file-count limits, extension allow-list, content sniffing in the worker
  * filenames sanitised, files stored under random UUID names (no path traversal)
  * per-IP rate limit on uploads, strict CORS allow-list, security headers, no stack traces in errors
"""
from __future__ import annotations

import hmac
import json
import logging
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from pathlib import Path

from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import search as search_mod
from . import services
from .config import Settings
from .db import Database
from .jobqueue import JobQueue
from .services import ApiError

log = logging.getLogger("docintel.api")


def _int(v, default, lo=0, hi=1000):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def _float(v):
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        raise ApiError(422, "invalid_value", f"'{v}' is not a number")


class RateLimiter:
    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self.hits: dict[str, deque] = defaultdict(deque)

    def allow(self, key: str, cost: int = 1) -> bool:
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) + cost > self.per_minute:
            return False
        q.extend([now] * cost)
        return True


def create_app(settings: Settings | None = None, start_workers: bool = True) -> Starlette:
    s = settings or Settings()
    s.ensure_dirs()
    db = Database(s.db_path)
    db.init()
    queue = JobQueue(db, s)
    limiter = RateLimiter(s.upload_rate_per_min)

    def guard(handler, public: bool = False):
        async def wrapped(request: Request):
            try:
                if s.api_key and not public:
                    supplied = request.headers.get("x-api-key", "")
                    if not hmac.compare_digest(supplied.encode(), s.api_key.encode()):
                        raise ApiError(401, "unauthorized", "Missing or invalid API key")
                return await handler(request)
            except ApiError as e:
                return JSONResponse({"error": {"code": e.code, "message": e.message, "details": e.details}}, status_code=e.status)
            except Exception:       # noqa: BLE001 - never leak internals
                log.exception("unhandled error on %s", request.url.path)
                return JSONResponse({"error": {"code": "internal_error", "message": "Internal server error"}}, status_code=500)
        return wrapped

    # ---------------------------------------------------------------- handlers
    async def health(request: Request):
        ok = await run_in_threadpool(lambda: db.conn().execute("SELECT 1").fetchone()[0] == 1)
        return JSONResponse({"status": "ok" if ok else "degraded", "workers": len(queue._threads)})

    async def upload(request: Request):
        client = request.client.host if request.client else "?"
        clen = request.headers.get("content-length")
        if clen and clen.isdigit() and int(clen) > s.max_upload_bytes * s.max_files_per_request:
            raise ApiError(413, "request_too_large", "Request body too large")
        form = await request.form(max_files=s.max_files_per_request, max_fields=20)
        files = [v for _, v in form.multi_items() if hasattr(v, "filename") and v.filename]
        if not files:
            raise ApiError(400, "no_files", "Send one or more files as multipart/form-data field 'files'")
        if len(files) > s.max_files_per_request:
            raise ApiError(413, "too_many_files", f"At most {s.max_files_per_request} files per request")
        if not limiter.allow(client, len(files)):
            raise ApiError(429, "rate_limited", "Upload rate limit exceeded; retry shortly")

        def work():
            accepted, rejected = [], []
            for f in files:
                try:
                    accepted.append(services.save_upload(db, s, queue, f.filename, f.file))
                except ApiError as e:
                    rejected.append({"filename": f.filename, "error": {"code": e.code, "message": e.message}})
            return accepted, rejected
        accepted, rejected = await run_in_threadpool(work)
        await form.close()
        code = 202 if accepted else 400
        return JSONResponse({"accepted": accepted, "rejected": rejected}, status_code=code)

    async def list_docs(request: Request):
        q = request.query_params
        return JSONResponse(await run_in_threadpool(services.list_documents, db, q.get("status"),
                                                    _int(q.get("limit"), 50, 1, 200), _int(q.get("offset"), 0)))

    async def get_doc(request: Request):
        return JSONResponse(await run_in_threadpool(services.get_document, db, request.path_params["doc_id"], True))

    async def get_status(request: Request):
        d = await run_in_threadpool(services.get_document, db, request.path_params["doc_id"])
        keys = ("id", "filename", "status", "stage", "progress", "page_count", "pages_done", "ocr_pages", "invoice_count",
                "error_code", "error", "attempts", "processing_ms", "invoices_needing_review")
        return JSONResponse({k: d.get(k) for k in keys})

    async def get_doc_pages(request: Request):
        q = request.query_params
        return JSONResponse(await run_in_threadpool(services.get_pages, db, request.path_params["doc_id"],
                                                    _int(q.get("start"), 1, 1, 10**6), _int(q.get("count"), 20, 1, 100)))

    async def reprocess_doc(request: Request):
        force = request.query_params.get("force", "").lower() in ("1", "true", "yes")
        return JSONResponse(await run_in_threadpool(services.reprocess, db, queue, request.path_params["doc_id"], force), status_code=202)

    async def reprocess_failed(request: Request):
        return JSONResponse(await run_in_threadpool(services.reprocess_all_failed, db, queue), status_code=202)

    async def delete_doc(request: Request):
        await run_in_threadpool(services.delete_document, db, s, request.path_params["doc_id"])
        return JSONResponse({"deleted": True})

    async def list_inv(request: Request):
        q = request.query_params
        return JSONResponse(await run_in_threadpool(services.list_invoices, db, q.get("status"),
                                                    _int(q.get("limit"), 50, 1, 200), _int(q.get("offset"), 0)))

    async def get_inv(request: Request):
        return JSONResponse(await run_in_threadpool(services.get_invoice, db, _int(request.path_params["invoice_id"], -1, -1, 10**12)))

    async def patch_inv(request: Request):
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ApiError(400, "bad_json", "Request body must be valid JSON")
        return JSONResponse(await run_in_threadpool(services.apply_correction, db, s,
                                                    _int(request.path_params["invoice_id"], -1, -1, 10**12), body))

    async def approve_inv(request: Request):
        return JSONResponse(await run_in_threadpool(services.approve_invoice, db, s,
                                                    _int(request.path_params["invoice_id"], -1, -1, 10**12)))

    async def do_search(request: Request):
        q = request.query_params
        mode = q.get("mode", "hybrid")
        if mode not in ("keyword", "semantic", "hybrid"):
            raise ApiError(422, "invalid_value", "mode must be keyword, semantic or hybrid")
        filters = {k: q.get(k) for k in ("supplier", "customer", "invoice_number", "currency", "status", "date_from",
                                         "date_to", "file_type", "doc_status") if q.get(k)}
        filters["min_total"], filters["max_total"] = _float(q.get("min_total")), _float(q.get("max_total"))
        return JSONResponse(await run_in_threadpool(search_mod.search, db, q.get("q"), mode, filters,
                                                    _int(q.get("limit"), 20, 1, 100), _int(q.get("offset"), 0)))

    async def get_stats(request: Request):
        return JSONResponse(await run_in_threadpool(services.stats, db))

    routes = [
        Route("/api/health", guard(health, public=True), methods=["GET"]),
        Route("/api/documents", guard(upload), methods=["POST"]),
        Route("/api/documents", guard(list_docs), methods=["GET"]),
        Route("/api/documents/reprocess-failed", guard(reprocess_failed), methods=["POST"]),
        Route("/api/documents/{doc_id}", guard(get_doc), methods=["GET"]),
        Route("/api/documents/{doc_id}", guard(delete_doc), methods=["DELETE"]),
        Route("/api/documents/{doc_id}/status", guard(get_status), methods=["GET"]),
        Route("/api/documents/{doc_id}/pages", guard(get_doc_pages), methods=["GET"]),
        Route("/api/documents/{doc_id}/reprocess", guard(reprocess_doc), methods=["POST"]),
        Route("/api/invoices", guard(list_inv), methods=["GET"]),
        Route("/api/invoices/{invoice_id:int}", guard(get_inv), methods=["GET"]),
        Route("/api/invoices/{invoice_id:int}", guard(patch_inv), methods=["PATCH"]),
        Route("/api/invoices/{invoice_id:int}/approve", guard(approve_inv), methods=["POST"]),
        Route("/api/search", guard(do_search), methods=["GET"]),
        Route("/api/stats", guard(get_stats), methods=["GET"]),
    ]

    if (Path(s.frontend_dir) / "index.html").exists():          # single-port deployment: UI + API
        routes.append(Mount("/", StaticFiles(directory=s.frontend_dir, html=True), name="ui"))

    class SecurityHeaders:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                return await self.app(scope, receive, send)

            async def send_wrap(msg):
                if msg["type"] == "http.response.start":
                    h = list(msg.get("headers", []))
                    h += [(b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
                          (b"referrer-policy", b"no-referrer"), (b"cache-control", b"no-store")]
                    msg["headers"] = h
                await send(msg)
            await self.app(scope, receive, send_wrap)

    @asynccontextmanager
    async def lifespan(app):
        if start_workers:
            queue.recover_stale()
            queue.start()
        yield
        queue.stop()

    origins = [o.strip() for o in s.cors_origins.split(",") if o.strip()]
    app = Starlette(routes=routes, lifespan=lifespan, middleware=[
        Middleware(SecurityHeaders),
        Middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET", "POST", "PATCH", "DELETE"],
                   allow_headers=["x-api-key", "content-type"], max_age=600),
    ])
    app.state.db, app.state.queue, app.state.settings = db, queue, s
    return app

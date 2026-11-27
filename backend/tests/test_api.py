"""HTTP API tests against the real ASGI app served by uvicorn (no mocks)."""
import io
import json
import time

import pytest
import requests

from eval.server import LiveServer


@pytest.fixture(scope="module")
def srv():
    with LiveServer(workers=2, upload_rate_per_min=10_000, max_upload_mb=2) as s:
        yield s


@pytest.fixture
def files(tmp_path, digital_pdf, make_inv, xlsx_summary):
    def _mk(n=1):
        return [digital_pdf(make_inv(), name=f"i{k}.pdf")[0] for k in range(n)]
    return _mk


def wait_done(srv, doc_id, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        st = srv.session.get(srv.url(f"/api/documents/{doc_id}/status")).json()
        if st["status"] in ("completed", "needs_review", "failed"):
            return st
        time.sleep(0.15)
    raise AssertionError("timeout")


def test_health_is_public_and_security_headers_present(srv):
    r = requests.get(srv.url("/api/health"))
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["x-frame-options"] == "DENY"


def test_upload_multiple_files_returns_202_and_processes(srv, files, xlsx_summary, scanned):
    pdfs = files(2)
    x, _ = xlsx_summary(2)
    img, _ = scanned(ext="png")
    r = srv.upload([str(p) for p in pdfs] + [str(x), str(img)])
    assert len(r["accepted"]) == 4 and not r["rejected"]
    for a in r["accepted"]:
        assert a["status"] in ("queued", "processing", "completed", "needs_review")
        st = wait_done(srv, a["id"])
        assert st["status"] != "failed" and st["progress"] == 100


def test_status_progress_fields(srv, files):
    doc = srv.upload([str(files(1)[0])])["accepted"][0]
    st = wait_done(srv, doc["id"])
    for k in ("id", "status", "stage", "progress", "page_count", "invoice_count", "processing_ms", "attempts"):
        assert k in st
    assert st["invoice_count"] == 1 and st["page_count"] == 1


def test_results_endpoint_returns_structured_json(srv, files, digital_pdf, make_inv):
    inv = make_inv()
    p, _ = digital_pdf(inv, name="res.pdf")
    doc = srv.upload([str(p)])["accepted"][0]
    wait_done(srv, doc["id"])
    d = srv.session.get(srv.url(f"/api/documents/{doc['id']}")).json()
    i = d["invoices"][0]
    assert i["invoice_number"].lstrip("#") == inv["invoice_number"].lstrip("#") and i["total"] == inv["total"]
    assert i["currency"] == inv["currency"] and len(i["line_items"]) == len(inv["line_items"])
    assert set(i) >= {"confidence", "evidence", "issues", "line_items", "status", "corrections"}
    assert d["events"] and d["pages"][0]["method"] == "text"
    pages = srv.session.get(srv.url(f"/api/documents/{doc['id']}/pages")).json()
    assert inv["supplier_name"] in pages["pages"][0]["text"]


def test_validation_errors_exposed_and_flag_review(srv, digital_pdf, make_inv):
    inv = make_inv(n_items=3); inv["total"] += 40
    doc = srv.upload([str(digital_pdf(inv, name="bad_total.pdf")[0])])["accepted"][0]
    wait_done(srv, doc["id"])
    d = srv.session.get(srv.url(f"/api/documents/{doc['id']}")).json()
    assert d["status"] == "needs_review"
    assert "TOTAL_MISMATCH" in {i["code"] for i in d["invoices"][0]["issues"]}


def test_keyword_semantic_hybrid_search_and_filters(srv, digital_pdf, make_inv):
    a, b = make_inv(), make_inv()
    a["supplier_name"] = "Zyxwvut Quasar Holdings Ltd"; b["supplier_name"] = "Mmmnnn Orbit Services Ltd"
    for inv, nm in ((a, "sa.pdf"), (b, "sb.pdf")):
        d = srv.upload([str(digital_pdf(inv, name=nm)[0])])["accepted"][0]; wait_done(srv, d["id"])
    q = lambda **kw: srv.session.get(srv.url("/api/search"), params=kw).json()
    kw = q(q="Zyxwvut", mode="keyword")
    assert kw["total"] == 1 and kw["results"][0]["invoices"][0]["supplier_name"].startswith("Zyxwvut")
    assert "<mark>" in (kw["results"][0]["snippet"] or "")
    sem = q(q="bills from vendor Quasar", mode="semantic")
    assert sem["results"] and sem["results"][0]["invoices"][0]["supplier_name"].startswith("Zyxwvut")
    assert q(q="Orbit", mode="hybrid")["results"][0]["invoices"][0]["supplier_name"].startswith("Mmmnnn")
    assert q(supplier="Quasar")["total"] == 1                               # pure filter, no text query
    assert q(q="Quasar", min_total=10**9)["total"] == 0                      # filter excludes it
    assert q(invoice_number=a["invoice_number"])["total"] >= 1
    assert q(q="zzzz-no-such-term-qqq", mode="keyword")["total"] == 0


def test_search_handles_hostile_query_strings(srv):
    for evil in ['"', "'; DROP TABLE documents;--", "a AND OR NOT (", "*", "\\", "NEAR(", "x" * 5000]:
        r = srv.session.get(srv.url("/api/search"), params={"q": evil, "mode": "hybrid"})
        assert r.status_code == 200, evil
    assert srv.session.get(srv.url("/api/documents")).status_code == 200      # tables intact


def test_manual_correction_revalidates_and_clears_error(srv, digital_pdf, make_inv):
    inv = make_inv(n_items=3); true_total = inv["total"]; inv["total"] += 40
    doc = srv.upload([str(digital_pdf(inv, name="corr.pdf")[0])])["accepted"][0]
    wait_done(srv, doc["id"])
    iid = srv.session.get(srv.url(f"/api/documents/{doc['id']}")).json()["invoices"][0]["id"]
    r = srv.session.patch(srv.url(f"/api/invoices/{iid}"), json={"fields": {"total": str(true_total)}})
    assert r.status_code == 200
    j = r.json()
    assert j["total"] == true_total and j["corrected"] == 1 and j["confidence"]["total"] == 1.0
    assert "TOTAL_MISMATCH" not in {i["code"] for i in j["issues"]} and j["status"] == "valid"
    assert j["corrections"][0]["field"] == "total" and j["corrections"][0]["old_value"] == str(inv["total"])
    assert srv.session.get(srv.url(f"/api/documents/{doc['id']}/status")).json()["status"] == "completed"


def test_correction_validation_and_errors(srv, digital_pdf, make_inv):
    doc = srv.upload([str(digital_pdf(make_inv(), name="c2.pdf")[0])])["accepted"][0]; wait_done(srv, doc["id"])
    iid = srv.session.get(srv.url(f"/api/documents/{doc['id']}")).json()["invoices"][0]["id"]
    u = srv.url(f"/api/invoices/{iid}")
    assert srv.session.patch(u, json={"fields": {"total": "abc"}}).status_code == 422
    assert srv.session.patch(u, json={"fields": {"invoice_date": "2024-02-31"}}).status_code == 422
    assert srv.session.patch(u, json={"fields": {"currency": "ZZZZ"}}).status_code == 422
    assert srv.session.patch(u, json={"fields": {"id": 5}}).status_code == 422
    assert srv.session.patch(u, data="{not json", headers={"content-type": "application/json"}).status_code == 400
    assert srv.session.patch(srv.url("/api/invoices/99999999"), json={"fields": {}}).status_code == 404
    r = srv.session.patch(u, json={"fields": {"customer_name": ""}})              # clearing a field is allowed
    assert r.status_code == 200 and r.json()["customer_name"] is None
    assert "MISSING_FIELD" in {i["code"] for i in r.json()["issues"]}


def test_line_item_correction_and_approval(srv, digital_pdf, make_inv):
    doc = srv.upload([str(digital_pdf(make_inv(n_items=2), name="c3.pdf")[0])])["accepted"][0]; wait_done(srv, doc["id"])
    inv = srv.session.get(srv.url(f"/api/documents/{doc['id']}")).json()["invoices"][0]
    items = inv["line_items"]; items[0]["amount"] += 1
    r = srv.session.patch(srv.url(f"/api/invoices/{inv['id']}"), json={"line_items": items})
    assert "LINE_AMOUNT_MISMATCH" in {i["code"] for i in r.json()["issues"]}
    a = srv.session.post(srv.url(f"/api/invoices/{inv['id']}/approve")).json()
    assert a["status"] == "approved" and a["review_status"] == "approved"


def test_reprocess_failed_job(srv, tmp_path):
    bad = tmp_path / "bad.pdf"; bad.write_bytes(b"%PDF-1.4\n garbage garbage")
    doc = srv.upload([str(bad)])["accepted"][0]
    st = wait_done(srv, doc["id"])
    assert st["status"] == "failed" and st["error_code"] == "corrupt_file"
    r = srv.session.post(srv.url(f"/api/documents/{doc['id']}/reprocess"))
    assert r.status_code == 202
    assert wait_done(srv, doc["id"])["attempts"] == 2
    bulk = srv.session.post(srv.url("/api/documents/reprocess-failed")).json()
    assert doc["id"] in bulk["document_ids"]
    wait_done(srv, doc["id"])


def test_reprocess_rules(srv, files):
    doc = srv.upload([str(files(1)[0])])["accepted"][0]; wait_done(srv, doc["id"])
    assert srv.session.post(srv.url(f"/api/documents/{doc['id']}/reprocess")).status_code == 409       # not failed
    assert srv.session.post(srv.url(f"/api/documents/{doc['id']}/reprocess?force=true")).status_code == 202
    wait_done(srv, doc["id"])
    assert srv.session.post(srv.url("/api/documents/nope/reprocess")).status_code == 404


def test_unsupported_extension_and_empty_file_rejected(srv, tmp_path):
    exe = tmp_path / "evil.exe"; exe.write_bytes(b"MZ" + bytes(100))
    empty = tmp_path / "empty.pdf"; empty.write_bytes(b"")
    r = requests.post(srv.url("/api/documents"), files=[("files", ("evil.exe", exe.read_bytes())), ("files", ("empty.pdf", b""))])
    j = r.json()
    assert r.status_code == 400 and not j["accepted"]
    assert {x["error"]["code"] for x in j["rejected"]} == {"unsupported_extension", "empty_file"}


def test_partial_batch_accepts_valid_and_reports_rejected(srv, files):
    p = files(1)[0]
    r = requests.post(srv.url("/api/documents"), files=[("files", ("ok.pdf", p.read_bytes())), ("files", ("x.sh", b"#!/bin/sh"))])
    j = r.json()
    assert r.status_code == 202 and len(j["accepted"]) == 1 and len(j["rejected"]) == 1


def test_oversized_upload_rejected_and_not_left_on_disk(srv):
    big = b"%PDF-1.4\n" + b"0" * (3 * 1024 * 1024)
    r = requests.post(srv.url("/api/documents"), files=[("files", ("big.pdf", big))])
    assert r.status_code == 400 and r.json()["rejected"][0]["error"]["code"] == "file_too_large"
    assert not [f for f in srv.settings.upload_dir.iterdir() if f.stat().st_size >= 3 * 1024 * 1024]


def test_path_traversal_filename_is_sanitised(srv, files):
    p = files(1)[0]
    r = requests.post(srv.url("/api/documents"), files=[("files", ("../../../etc/passwd.pdf", p.read_bytes()))])
    a = r.json()["accepted"][0]
    assert "/" not in a["filename"] and ".." not in a["filename"]
    assert all(f.parent == srv.settings.upload_dir for f in srv.settings.upload_dir.iterdir())
    assert not (srv.settings.data_dir.parent / "etc").exists()


def test_no_files_and_unknown_routes(srv):
    assert requests.post(srv.url("/api/documents"), data={"x": "y"}).status_code == 400
    assert requests.get(srv.url("/api/documents/does-not-exist")).status_code == 404
    assert requests.get(srv.url("/api/nope")).status_code == 404
    assert requests.get(srv.url("/api/search?mode=bogus")).status_code == 422
    assert requests.get(srv.url("/api/invoices/abc")).status_code == 404


def test_list_pagination_and_stats(srv):
    j = srv.session.get(srv.url("/api/documents?limit=2&offset=0")).json()
    assert len(j["items"]) <= 2 and j["total"] >= 1 and "stored_name" not in j["items"][0]
    st = srv.session.get(srv.url("/api/stats")).json()
    assert st["invoices"]["total"] >= 1 and "queue" in st
    assert srv.session.get(srv.url("/api/documents?status=failed")).json()["items"] is not None


def test_concurrent_uploads_all_processed(srv, digital_pdf, make_inv):
    import concurrent.futures as cf
    paths = [str(digital_pdf(make_inv(), name=f"cc{k}.pdf")[0]) for k in range(16)]
    with cf.ThreadPoolExecutor(8) as ex:
        res = list(ex.map(lambda p: srv.upload([p]), paths))
    ids = [r["accepted"][0]["id"] for r in res]
    assert len(set(ids)) == 16
    assert all(wait_done(srv, i, 90)["status"] != "failed" for i in ids)


def test_delete_document(srv, files):
    doc = srv.upload([str(files(1)[0])])["accepted"][0]; wait_done(srv, doc["id"])
    assert srv.session.delete(srv.url(f"/api/documents/{doc['id']}")).json() == {"deleted": True}
    assert srv.session.get(srv.url(f"/api/documents/{doc['id']}")).status_code == 404
    assert srv.session.get(srv.url("/api/search?q=anything")).status_code == 200


def test_api_key_authentication():
    with LiveServer(workers=0, api_key="s3cret-key") as s:
        assert requests.get(s.url("/api/health")).status_code == 200                      # health stays public
        assert requests.get(s.url("/api/documents")).status_code == 401
        assert requests.get(s.url("/api/documents"), headers={"X-API-Key": "wrong"}).status_code == 401
        assert requests.get(s.url("/api/documents"), headers={"X-API-Key": "s3cret-key"}).status_code == 200


def test_upload_rate_limit():
    with LiveServer(workers=0, upload_rate_per_min=3) as s:
        codes = [requests.post(s.url("/api/documents"), files=[("files", ("a.csv", b"a,b\n1,2\n"))]).status_code for _ in range(5)]
        assert codes[:3] == [202] * 3 and 429 in codes[3:]


def test_cors_only_allows_configured_origin(srv):
    ok = requests.options(srv.url("/api/documents"), headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST"})
    bad = requests.options(srv.url("/api/documents"), headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:3000"
    assert "access-control-allow-origin" not in bad.headers


def test_state_survives_restart(tmp_path, digital_pdf, make_inv):
    data = str(tmp_path / "persist")
    with LiveServer(data_dir=data, workers=1) as s1:
        d = s1.upload([str(digital_pdf(make_inv(), name="p.pdf")[0])])["accepted"][0]; wait_done(s1, d["id"])
    with LiveServer(data_dir=data, workers=1) as s2:
        got = s2.session.get(s2.url(f"/api/documents/{d['id']}")).json()
        assert got["invoices"] and got["status"] in ("completed", "needs_review")

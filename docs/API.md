# REST API

Base URL `http://localhost:8000`. If `API_KEY` is set, send `X-API-Key: <key>` on every call except `GET /api/health`.
Errors: `{"error": {"code": "...", "message": "...", "details": null}}` with a meaningful HTTP status.

| Method & path | Purpose |
|---|---|
| `POST /api/documents` | Upload one or many files (`multipart/form-data`, field `files`). `202` with `{accepted:[doc…], rejected:[{filename,error}]}`; processing is asynchronous. Limits → `413`/`415`/`429`. |
| `GET /api/documents?status=&limit=&offset=` | List documents (status: queued, processing, completed, needs_review, failed). |
| `GET /api/documents/{id}/status` | Lightweight progress: `status, stage, progress(0-100), pages_done, page_count, error_code, attempts…` |
| `GET /api/documents/{id}` | Full result: document, processing events, page summary, **invoices** (fields, line items, confidence, evidence, issues, cross-checks, corrections). |
| `GET /api/documents/{id}/pages?start=&count=` | Extracted text per page/sheet. |
| `POST /api/documents/{id}/reprocess[?force=true]` | Re-queue a failed document (`force` also re-runs finished ones, discarding corrections). `409` if already running. |
| `POST /api/documents/reprocess-failed` | Re-queue every failed document. |
| `DELETE /api/documents/{id}` | Delete document, derived data and file. |
| `GET /api/invoices?status=needs_review` | List invoices (review queue). |
| `GET /api/invoices/{id}` | One invoice. |
| `PATCH /api/invoices/{id}` | Manual correction: `{"fields": {"total": "125.50", "customer_name": ""}, "line_items": [...], "approve": false}`. Values are validated (`422` on bad input); clearing with `""`/`null` is allowed. Re-validates and updates relations. |
| `POST /api/invoices/{id}/approve` | Mark reviewed/approved. |
| `GET /api/search?q=&mode=hybrid\|keyword\|semantic&supplier=&customer=&invoice_number=&currency=&status=&date_from=&date_to=&min_total=&max_total=&file_type=&limit=&offset=` | Search with filters; `q` optional (pure filtering). Snippets contain `<mark>` markers. |
| `GET /api/stats` | Counts, average/max processing time, queue depth. |
| `GET /api/health` | Liveness (public). |

Example:

```bash
curl -F files=@invoice.pdf -F files=@ledger.xlsx http://localhost:8000/api/documents
curl http://localhost:8000/api/documents/<id>/status
curl http://localhost:8000/api/documents/<id>
curl "http://localhost:8000/api/search?q=bills+from+vendor+Northwind&mode=semantic"
curl -X PATCH -H 'content-type: application/json' -d '{"fields":{"total":"119.88"}}' http://localhost:8000/api/invoices/12
```

Invoice JSON (abridged):

```json
{"id": 12, "invoice_number": "INV-202552744", "invoice_date": "2025-07-17", "supplier_name": "Orion Electronics LLC",
 "customer_name": "Evergreen Schools Trust", "subtotal": 99.9, "tax": 19.98, "total": 119.88, "currency": "BDT",
 "line_items": [{"description": "Cotton Fabric (metre)", "quantity": 1, "unit_price": 49.9, "amount": 49.9}],
 "confidence": {"total": 0.97, "customer_name": 0.92}, "evidence": {"total": "Grand Total BDT 119.88"},
 "issues": [], "status": "valid", "extraction_method": "rules"}
```

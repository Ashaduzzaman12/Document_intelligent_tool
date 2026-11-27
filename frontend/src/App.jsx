import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, getKey, setKey } from "./api.js";

const ACTIVE = new Set(["queued", "processing"]);
const FIELDS = [
  ["invoice_number", "Invoice number", "text"],
  ["invoice_date", "Invoice date", "date"],
  ["supplier_name", "Supplier", "text"],
  ["customer_name", "Customer", "text"],
  ["currency", "Currency", "text"],
  ["subtotal", "Subtotal", "number"],
  ["tax", "Tax", "number"],
  ["total", "Total", "number"],
];
const ACCEPT = ".pdf,.jpg,.jpeg,.png,.tif,.tiff,.xlsx,.xls,.csv";

const fmtMoney = (v, cur) => (v == null ? "—" : `${cur ? cur + " " : ""}${Number(v).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`);
const fmtSize = (b) => (b > 1e6 ? (b / 1e6).toFixed(1) + " MB" : Math.max(1, Math.round(b / 1e3)) + " KB");
const fmtTime = (ts) => (ts ? new Date(ts * 1000).toLocaleString() : "");
const fmtMs = (ms) => (ms == null ? "—" : ms < 1000 ? ms + " ms" : (ms / 1000).toFixed(1) + " s");

function useInterval(fn, ms) {
  const ref = useRef(fn);
  ref.current = fn;
  useEffect(() => { if (ms == null) return; const t = setInterval(() => ref.current(), ms); return () => clearInterval(t); }, [ms]);
}

function Badge({ status }) {
  const label = { queued: "Queued", processing: "Processing", completed: "Completed", needs_review: "Needs review", failed: "Failed", valid: "Valid", approved: "Approved" }[status] || status;
  return <span className={`badge b-${status}`}>{label}</span>;
}

function Progress({ value, status }) {
  return (
    <div className="progress" role="progressbar" aria-valuenow={value} aria-valuemin={0} aria-valuemax={100} aria-label="Processing progress">
      <div className={`bar ${status === "failed" ? "bar-failed" : ""}`} style={{ width: `${Math.max(2, value || 0)}%` }} />
    </div>
  );
}

/* Renders server snippets that contain <mark> tags without using innerHTML (no XSS surface). */
function Snippet({ text }) {
  if (!text) return null;
  const parts = String(text).split(/(<mark>|<\/mark>)/);
  let on = false;
  return (
    <p className="snippet">
      {parts.map((p, i) => {
        if (p === "<mark>") { on = true; return null; }
        if (p === "</mark>") { on = false; return null; }
        return on ? <mark key={i}>{p}</mark> : <span key={i}>{p}</span>;
      })}
    </p>
  );
}

/* ----------------------------------------------------------------------------------------- Upload */
function UploadPanel({ onUploaded }) {
  const [drag, setDrag] = useState(false);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState(null);
  const input = useRef(null);

  const send = async (fileList) => {
    const files = [...fileList];
    if (!files.length) return;
    setBusy(true); setMsg(null);
    try {
      const res = await api.upload(files);
      onUploaded(res.accepted);
      if (res.rejected.length) setMsg({ kind: "warn", text: res.rejected.map((r) => `${r.filename}: ${r.error.message}`).join(" · ") });
      else setMsg({ kind: "ok", text: `${res.accepted.length} file(s) queued for processing.` });
    } catch (e) {
      const rejected = e.data?.rejected;
      setMsg({ kind: "err", text: rejected?.length ? rejected.map((r) => `${r.filename}: ${r.error.message}`).join(" · ") : e.message });
    } finally { setBusy(false); if (input.current) input.current.value = ""; }
  };

  return (
    <section className="card">
      <div
        className={`drop ${drag ? "drop-on" : ""}`}
        onDragOver={(e) => { e.preventDefault(); setDrag(true); }}
        onDragLeave={() => setDrag(false)}
        onDrop={(e) => { e.preventDefault(); setDrag(false); send(e.dataTransfer.files); }}
      >
        <p className="drop-title">Drop invoices here</p>
        <p className="muted">PDF, JPG, PNG, TIFF, XLSX, XLS or CSV — multiple files at once</p>
        <button className="btn primary" disabled={busy} onClick={() => input.current?.click()}>{busy ? "Uploading…" : "Choose files"}</button>
        <input ref={input} data-testid="file-input" type="file" multiple accept={ACCEPT} hidden onChange={(e) => send(e.target.files)} />
      </div>
      {msg && <p className={`notice n-${msg.kind}`} role="status">{msg.text}</p>}
    </section>
  );
}

/* ------------------------------------------------------------------------------------- Documents */
function DocumentsTable({ docs, onOpen, onRefresh, status, setStatus }) {
  const failed = docs.filter((d) => d.status === "failed").length;
  const retryAll = async () => { await api.reprocessFailed(); onRefresh(); };
  return (
    <section className="card">
      <div className="card-head">
        <h2>Documents</h2>
        <div className="row">
          <select aria-label="Filter by status" value={status} onChange={(e) => setStatus(e.target.value)}>
            <option value="">All statuses</option>
            {["queued", "processing", "completed", "needs_review", "failed"].map((s) => <option key={s} value={s}>{s.replace("_", " ")}</option>)}
          </select>
          {failed > 0 && <button className="btn" onClick={retryAll}>Retry {failed} failed</button>}
        </div>
      </div>
      {docs.length === 0 ? <p className="empty">No documents yet. Upload some above.</p> : (
        <div className="table-wrap">
          <table>
            <thead><tr><th>File</th><th>Status</th><th>Progress</th><th className="num">Pages</th><th className="num">Invoices</th><th className="num">Time</th></tr></thead>
            <tbody>
              {docs.map((d) => (
                <tr key={d.id} className="clickable" onClick={() => onOpen(d.id)} tabIndex={0} onKeyDown={(e) => e.key === "Enter" && onOpen(d.id)}>
                  <td><div className="fname">{d.filename}</div><div className="muted small">{String(d.file_type || "").toUpperCase()} · {fmtSize(d.size_bytes)}</div></td>
                  <td><Badge status={d.status} />{d.invoices_needing_review > 0 && <span className="muted small"> {d.invoices_needing_review} to review</span>}</td>
                  <td style={{ minWidth: 120 }}>{ACTIVE.has(d.status) ? <><Progress value={d.progress} status={d.status} /><span className="muted small">{d.stage}{d.page_count ? ` · ${d.pages_done}/${d.page_count} pages` : ""}</span></> : d.status === "failed" ? <span className="err small" title={d.error}>{d.error_code}</span> : <span className="muted small">done</span>}</td>
                  <td className="num">{d.page_count || "—"}</td>
                  <td className="num">{d.invoice_count || "—"}</td>
                  <td className="num">{fmtMs(d.processing_ms)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

/* ------------------------------------------------------------------------------- Invoice editor */
function confClass(c, present) {
  if (!present) return "conf-missing";
  if (c == null) return "conf-ok";
  return c >= 0.85 ? "conf-high" : c >= 0.6 ? "conf-mid" : "conf-low";
}

function InvoiceEditor({ inv, onChange }) {
  const toForm = (i) => ({ ...Object.fromEntries(FIELDS.map(([k]) => [k, i[k] ?? ""])) });
  const [form, setForm] = useState(toForm(inv));
  const [items, setItems] = useState(inv.line_items);
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState(null);

  useEffect(() => { setForm(toForm(inv)); setItems(inv.line_items); setErr(null); }, [inv.id, inv.updated_at, inv.corrected, inv.status, inv.total, inv.line_items.length]); // eslint-disable-line

  const dirtyFields = FIELDS.filter(([k]) => String(form[k] ?? "") !== String(inv[k] ?? "")).map(([k]) => k);
  const itemsDirty = JSON.stringify(items) !== JSON.stringify(inv.line_items);
  const dirty = dirtyFields.length > 0 || itemsDirty;
  const issuesByField = useMemo(() => { const m = {}; inv.issues.forEach((i) => { if (i.field) (m[i.field] ||= []).push(i); }); return m; }, [inv.issues]);

  const save = async (approve = false) => {
    setSaving(true); setErr(null);
    try {
      const body = { fields: Object.fromEntries(dirtyFields.map((k) => [k, form[k]])), approve };
      if (itemsDirty) body.line_items = items;
      onChange(await api.correct(inv.id, body));
    } catch (e) { setErr(e.message); } finally { setSaving(false); }
  };
  const approve = async () => { setSaving(true); try { dirty ? await save(true) : onChange(await api.approve(inv.id)); } catch (e) { setErr(e.message); } finally { setSaving(false); } };
  const setItem = (idx, k, v) => setItems(items.map((it, i) => (i === idx ? { ...it, [k]: v } : it)));

  return (
    <article className="invoice" aria-label={`Invoice ${inv.invoice_number || "(no number)"}`}>
      <header className="inv-head">
        <div>
          <h3>{inv.invoice_number || <span className="err">No invoice number</span>}</h3>
          <p className="muted small">{inv.source_ref ? inv.source_ref : inv.page_start ? `pages ${inv.page_start}${inv.page_end !== inv.page_start ? "–" + inv.page_end : ""}` : ""} · extracted by {inv.extraction_method}{inv.ocr_confidence != null ? ` · OCR ${Math.round(inv.ocr_confidence)}%` : ""}{inv.corrected ? " · manually corrected" : ""}</p>
        </div>
        <Badge status={inv.status} />
      </header>

      {inv.issues.filter((i) => i.severity !== "info").length > 0 && (
        <ul className="issues" aria-label="Validation issues">
          {inv.issues.filter((i) => i.severity !== "info").map((i) => (
            <li key={i.id} className={`issue sev-${i.severity}`}><span className="code">{i.code}</span> {i.message}</li>
          ))}
        </ul>
      )}

      <div className="fields">
        {FIELDS.map(([k, label, type]) => {
          const present = form[k] !== "" && form[k] != null;
          const bad = (issuesByField[k] || []).some((i) => i.severity === "error");
          return (
            <label key={k} className={`field ${bad ? "field-bad" : ""}`}>
              <span className="flabel">{label}<i className={`dot ${confClass(inv.confidence[k], inv[k] != null)}`} title={inv.confidence[k] != null ? `confidence ${Math.round(inv.confidence[k] * 100)}%` : "not found"} /></span>
              <input
                type={type === "number" ? "text" : type} inputMode={type === "number" ? "decimal" : undefined}
                value={form[k] ?? ""} placeholder={present ? "" : "not found"}
                onChange={(e) => setForm({ ...form, [k]: e.target.value })}
                aria-label={label} data-field={k}
              />
              {inv.evidence[k] && <span className="evidence" title={inv.evidence[k]}>{inv.evidence[k]}</span>}
            </label>
          );
        })}
      </div>

      <div className="items">
        <div className="card-head"><h4>Line items</h4><button className="btn small" onClick={() => setItems([...items, { description: "", quantity: null, unit_price: null, amount: null }])}>+ Add</button></div>
        {items.length === 0 ? <p className="muted small">No line items extracted.</p> : (
          <div className="table-wrap">
            <table className="items-table">
              <thead><tr><th>Description</th><th className="num">Qty</th><th className="num">Unit price</th><th className="num">Amount</th><th /></tr></thead>
              <tbody>
                {items.map((it, i) => (
                  <tr key={i}>
                    <td><input aria-label={`Item ${i + 1} description`} value={it.description ?? ""} onChange={(e) => setItem(i, "description", e.target.value)} /></td>
                    {["quantity", "unit_price", "amount"].map((k) => <td key={k} className="num"><input className="numin" aria-label={`Item ${i + 1} ${k}`} value={it[k] ?? ""} onChange={(e) => setItem(i, k, e.target.value)} /></td>)}
                    <td><button className="icon" aria-label={`Remove item ${i + 1}`} onClick={() => setItems(items.filter((_, j) => j !== i))}>×</button></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {inv.cross_checks.length > 0 && (
        <div className="cross">
          <h4>Cross-verification</h4>
          {inv.cross_checks.map((c) => (
            <p key={c.id} className={`small ${c.result === "mismatch" ? "err" : ""}`}>
              {c.kind}: <strong>{c.result}</strong>{c.differences.length ? " — " + c.differences.map((d) => `${d.field}: ${d.left} vs ${d.right}`).join("; ") : ""}
            </p>
          ))}
        </div>
      )}

      {inv.corrections.length > 0 && (
        <details className="history"><summary>Correction history ({inv.corrections.length})</summary>
          <ul>{inv.corrections.map((c, i) => <li key={i} className="small">{fmtTime(c.created_at)} — <b>{c.field}</b>: {String(c.old_value ?? "∅").slice(0, 40)} → {String(c.new_value ?? "∅").slice(0, 40)}</li>)}</ul>
        </details>
      )}

      {err && <p className="notice n-err" role="alert">{err}</p>}
      <footer className="actions">
        <button className="btn primary" disabled={!dirty || saving} onClick={() => save(false)}>{saving ? "Saving…" : "Save corrections"}</button>
        <button className="btn" disabled={saving || inv.status === "approved"} onClick={approve}>{inv.status === "approved" ? "Approved ✓" : "Approve"}</button>
        {dirty && <button className="btn ghost" onClick={() => { setForm(toForm(inv)); setItems(inv.line_items); }}>Discard</button>}
      </footer>
    </article>
  );
}

/* ------------------------------------------------------------------------------- Document detail */
function DocumentDetail({ id, onBack, onChanged }) {
  const [doc, setDoc] = useState(null);
  const [err, setErr] = useState(null);
  const [page, setPage] = useState(1);
  const [pageText, setPageText] = useState(null);
  const load = useCallback(async () => { try { setDoc(await api.doc(id)); setErr(null); } catch (e) { setErr(e.message); } }, [id]);
  useEffect(() => { load(); }, [load]);
  useInterval(load, doc && ACTIVE.has(doc.status) ? 1500 : null);
  useEffect(() => { (async () => { try { const r = await api.pages(id, page, 1); setPageText(r.pages[0] || null); } catch { setPageText(null); } })(); }, [id, page, doc?.status]);

  if (err) return <section className="card"><button className="btn ghost" onClick={onBack}>← Back</button><p className="notice n-err">{err}</p></section>;
  if (!doc) return <section className="card"><p className="muted">Loading…</p></section>;
  const replace = (inv) => { setDoc({ ...doc, invoices: doc.invoices.map((i) => (i.id === inv.id ? inv : i)) }); onChanged(); load(); };
  const retry = async (force) => { await api.reprocess(id, force); load(); onChanged(); };
  const remove = async () => { if (confirm(`Delete ${doc.filename}? This removes its extracted data.`)) { await api.remove(id); onChanged(); onBack(); } };

  return (
    <div className="detail">
      <div className="card">
        <div className="card-head">
          <div className="row"><button className="btn ghost" onClick={onBack}>← Back</button><h2>{doc.filename}</h2><Badge status={doc.status} /></div>
          <div className="row">
            {doc.status === "failed" && <button className="btn primary" onClick={() => retry(false)}>Reprocess</button>}
            {(doc.status === "completed" || doc.status === "needs_review") && <button className="btn" onClick={() => retry(true)} title="Re-run extraction; discards corrections">Re-run</button>}
            <button className="btn ghost danger" onClick={remove}>Delete</button>
          </div>
        </div>
        <dl className="meta">
          <div><dt>Type</dt><dd>{String(doc.file_type).toUpperCase()}</dd></div>
          <div><dt>Size</dt><dd>{fmtSize(doc.size_bytes)}</dd></div>
          <div><dt>Pages</dt><dd>{doc.page_count}{doc.ocr_pages ? ` (${doc.ocr_pages} OCR)` : ""}</dd></div>
          <div><dt>Processing time</dt><dd>{fmtMs(doc.processing_ms)}</dd></div>
          <div><dt>Attempts</dt><dd>{doc.attempts}</dd></div>
          <div><dt>Uploaded</dt><dd>{fmtTime(doc.created_at)}</dd></div>
        </dl>
        {ACTIVE.has(doc.status) && <><Progress value={doc.progress} status={doc.status} /><p className="muted small">{doc.stage} — {doc.progress}%{doc.page_count ? ` · ${doc.pages_done}/${doc.page_count} pages` : ""}</p></>}
        {doc.status === "failed" && <p className="notice n-err" role="alert"><b>{doc.error_code}</b>: {doc.error}</p>}
        {doc.duplicate_of && <p className="notice n-warn">This file is byte-identical to an earlier upload.</p>}
      </div>

      {doc.invoices.length === 0 && !ACTIVE.has(doc.status) && doc.status !== "failed" && <section className="card"><p className="empty">No invoice data was identified in this document.</p></section>}
      {doc.invoices.map((inv) => <section className="card" key={inv.id}><InvoiceEditor inv={inv} onChange={replace} /></section>)}

      <section className="card">
        <div className="card-head">
          <h3>Extracted text</h3>
          {doc.page_count > 1 && <div className="row"><button className="btn small" disabled={page <= 1} onClick={() => setPage(page - 1)}>‹</button><span className="muted small">{doc.pages[0]?.label ? "sheet" : "page"} {page} / {doc.page_count}</span><button className="btn small" disabled={page >= doc.page_count} onClick={() => setPage(page + 1)}>›</button></div>}
        </div>
        {pageText ? <><p className="muted small">{pageText.label ? `Sheet “${pageText.label}” · ` : ""}via {pageText.method}{pageText.ocr_confidence != null ? ` · OCR confidence ${Math.round(pageText.ocr_confidence)}%` : ""}</p><pre className="text" tabIndex={0}>{pageText.text || "(no text)"}</pre></> : <p className="muted small">No text available.</p>}
      </section>

      <section className="card">
        <h3>Processing history</h3>
        <ol className="timeline">{doc.events.map((e, i) => <li key={i} className={`lvl-${e.level}`}><span className="small muted">{fmtTime(e.ts)}</span> <b>{e.stage}</b> {e.message}{e.duration_ms != null ? <span className="muted small"> ({fmtMs(e.duration_ms)})</span> : null}</li>)}</ol>
      </section>
    </div>
  );
}

/* ----------------------------------------------------------------------------------- Review queue */
function ReviewQueue({ onOpen, tick }) {
  const [data, setData] = useState(null);
  useEffect(() => { api.invoices({ status: "needs_review", limit: 100 }).then(setData).catch(() => setData({ items: [], total: 0 })); }, [tick]);
  if (!data) return <section className="card"><p className="muted">Loading…</p></section>;
  return (
    <section className="card">
      <div className="card-head"><h2>Manual review queue</h2><span className="muted">{data.total} invoice(s)</span></div>
      {data.items.length === 0 ? <p className="empty">Nothing needs review 🎉</p> : (
        <ul className="review-list">
          {data.items.map((inv) => (
            <li key={inv.id}>
              <button className="review-item" onClick={() => onOpen(inv.document_id)}>
                <div><b>{inv.invoice_number || "(no number)"}</b> <span className="muted">· {inv.supplier_name || "unknown supplier"} · {inv.filename}</span></div>
                <div className="chips">{[...new Set(inv.issues.filter((i) => i.severity !== "info").map((i) => i.code))].map((c) => <span className="chip" key={c}>{c}</span>)}</div>
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

/* ----------------------------------------------------------------------------------------- Search */
function SearchView({ onOpen }) {
  const [q, setQ] = useState("");
  const [mode, setMode] = useState("hybrid");
  const [f, setF] = useState({ supplier: "", customer: "", currency: "", status: "", date_from: "", date_to: "", min_total: "", max_total: "" });
  const [res, setRes] = useState(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState(null);
  const run = async (e) => {
    e?.preventDefault(); setBusy(true); setErr(null);
    try { setRes(await api.search({ q, mode, ...f, limit: 30 })); } catch (x) { setErr(x.message); } finally { setBusy(false); }
  };
  const set = (k) => (e) => setF({ ...f, [k]: e.target.value });
  return (
    <section className="card">
      <h2>Search documents</h2>
      <form onSubmit={run} className="search-form" role="search">
        <div className="row grow">
          <input className="grow" aria-label="Search query" placeholder="Search text, supplier, invoice number… (try “bills from vendor Northwind”)" value={q} onChange={(e) => setQ(e.target.value)} />
          <select aria-label="Search mode" value={mode} onChange={(e) => setMode(e.target.value)}>
            <option value="hybrid">Hybrid</option><option value="keyword">Keyword</option><option value="semantic">Semantic</option>
          </select>
          <button className="btn primary" disabled={busy}>{busy ? "Searching…" : "Search"}</button>
        </div>
        <div className="filters">
          <input aria-label="Supplier filter" placeholder="Supplier" value={f.supplier} onChange={set("supplier")} />
          <input aria-label="Customer filter" placeholder="Customer" value={f.customer} onChange={set("customer")} />
          <input aria-label="Currency filter" placeholder="Currency (USD)" value={f.currency} onChange={set("currency")} maxLength={3} />
          <select aria-label="Invoice status filter" value={f.status} onChange={set("status")}><option value="">Any status</option><option value="valid">Valid</option><option value="needs_review">Needs review</option><option value="approved">Approved</option></select>
          <label className="inline">From <input type="date" aria-label="Date from" value={f.date_from} onChange={set("date_from")} /></label>
          <label className="inline">To <input type="date" aria-label="Date to" value={f.date_to} onChange={set("date_to")} /></label>
          <input aria-label="Minimum total" placeholder="Min total" inputMode="decimal" value={f.min_total} onChange={set("min_total")} />
          <input aria-label="Maximum total" placeholder="Max total" inputMode="decimal" value={f.max_total} onChange={set("max_total")} />
        </div>
      </form>
      {err && <p className="notice n-err" role="alert">{err}</p>}
      {res && (
        <div className="results" aria-live="polite">
          <p className="muted small">{res.total} result(s)</p>
          {res.results.map((r) => (
            <button key={r.document.id} className="result" onClick={() => onOpen(r.document.id)}>
              <div className="row between"><b>{r.document.filename}</b><Badge status={r.document.status} /></div>
              {r.invoices.map((i) => <div key={i.id} className="small muted">{i.invoice_number || "—"} · {i.supplier_name || "—"} → {i.customer_name || "—"} · {i.invoice_date || "no date"} · <b>{fmtMoney(i.total, i.currency)}</b></div>)}
              <Snippet text={r.snippet} />
            </button>
          ))}
          {res.results.length === 0 && <p className="empty">No matches.</p>}
        </div>
      )}
    </section>
  );
}

/* ------------------------------------------------------------------------------------------ Shell */
function Stats({ stats }) {
  if (!stats) return null;
  const d = stats.documents;
  const total = Object.values(d).reduce((a, b) => a + b, 0);
  const items = [["Documents", total], ["In progress", (d.queued || 0) + (d.processing || 0)], ["Needs review", stats.invoices.needs_review], ["Failed", d.failed || 0], ["Avg. time", fmtMs(stats.avg_processing_ms)]];
  return <div className="stats" aria-label="Summary">{items.map(([k, v]) => <div key={k} className="stat"><div className="stat-v">{v}</div><div className="stat-k">{k}</div></div>)}</div>;
}

export default function App() {
  const [view, setView] = useState("documents");
  const [openId, setOpenId] = useState(null);
  const [docs, setDocs] = useState([]);
  const [status, setStatus] = useState("");
  const [stats, setStats] = useState(null);
  const [authErr, setAuthErr] = useState(false);
  const [tick, setTick] = useState(0);
  const [keyDraft, setKeyDraft] = useState(getKey());

  const refresh = useCallback(async () => {
    try {
      const [l, s] = await Promise.all([api.listDocs({ limit: 100, ...(status ? { status } : {}) }), api.stats()]);
      setDocs(l.items); setStats(s); setAuthErr(false); setTick((t) => t + 1);
    } catch (e) { if (e.status === 401) setAuthErr(true); }
  }, [status]);
  useEffect(() => { refresh(); }, [refresh]);
  const anyActive = docs.some((d) => ACTIVE.has(d.status));
  useInterval(refresh, authErr ? null : anyActive ? 1500 : 8000);

  const open = (id) => { setOpenId(id); setView("detail"); window.scrollTo(0, 0); };
  const nav = (v) => { setView(v); setOpenId(null); };

  if (authErr) {
    return (
      <main className="shell narrow"><section className="card">
        <h1>API key required</h1>
        <p className="muted">This server requires an API key.</p>
        <form className="row" onSubmit={(e) => { e.preventDefault(); setKey(keyDraft); refresh(); }}>
          <input type="password" aria-label="API key" className="grow" value={keyDraft} onChange={(e) => setKeyDraft(e.target.value)} />
          <button className="btn primary">Continue</button>
        </form>
      </section></main>
    );
  }

  return (
    <>
      <header className="topbar">
        <div className="brand"><span className="logo" aria-hidden>▤</span> DocIntel</div>
        <nav aria-label="Main">
          {[["documents", "Documents"], ["review", `Review${stats?.invoices.needs_review ? ` (${stats.invoices.needs_review})` : ""}`], ["search", "Search"]].map(([k, l]) => (
            <button key={k} className={`tab ${view === k || (view === "detail" && k === "documents") ? "on" : ""}`} onClick={() => nav(k)} aria-current={view === k ? "page" : undefined}>{l}</button>
          ))}
        </nav>
      </header>
      <main className="shell">
        {view !== "detail" && <Stats stats={stats} />}
        {view === "documents" && <><UploadPanel onUploaded={refresh} /><DocumentsTable docs={docs} onOpen={open} onRefresh={refresh} status={status} setStatus={setStatus} /></>}
        {view === "review" && <ReviewQueue onOpen={open} tick={tick} />}
        {view === "search" && <SearchView onOpen={open} />}
        {view === "detail" && openId && <DocumentDetail id={openId} onBack={() => nav("documents")} onChanged={refresh} />}
      </main>
    </>
  );
}

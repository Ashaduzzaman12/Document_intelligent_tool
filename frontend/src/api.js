// Thin fetch wrapper. API key (if the backend requires one) is kept in localStorage.
const BASE = typeof __API_BASE__ === "string" ? __API_BASE__ : "";

export const getKey = () => { try { return localStorage.getItem("docintel_api_key") || ""; } catch { return ""; } };
export const setKey = (k) => { try { localStorage.setItem("docintel_api_key", k); } catch { /* storage unavailable */ } };

async function req(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  const key = getKey();
  if (key) headers["X-API-Key"] = key;
  if (opts.json !== undefined) { headers["Content-Type"] = "application/json"; opts = { ...opts, body: JSON.stringify(opts.json) }; }
  const res = await fetch(BASE + path, { ...opts, headers });
  let data = null;
  try { data = await res.json(); } catch { /* empty body */ }
  if (!res.ok) {
    const e = new Error(data?.error?.message || `Request failed (${res.status})`);
    e.status = res.status; e.code = data?.error?.code; e.data = data;
    throw e;
  }
  return data;
}

export const api = {
  health: () => req("/api/health"),
  stats: () => req("/api/stats"),
  listDocs: (p = {}) => req("/api/documents?" + new URLSearchParams(p)),
  doc: (id) => req(`/api/documents/${id}`),
  pages: (id, start = 1, count = 20) => req(`/api/documents/${id}/pages?start=${start}&count=${count}`),
  upload: (files) => { const fd = new FormData(); files.forEach((f) => fd.append("files", f, f.name)); return req("/api/documents", { method: "POST", body: fd }); },
  reprocess: (id, force = false) => req(`/api/documents/${id}/reprocess${force ? "?force=true" : ""}`, { method: "POST" }),
  reprocessFailed: () => req("/api/documents/reprocess-failed", { method: "POST" }),
  remove: (id) => req(`/api/documents/${id}`, { method: "DELETE" }),
  invoices: (p = {}) => req("/api/invoices?" + new URLSearchParams(p)),
  correct: (id, body) => req(`/api/invoices/${id}`, { method: "PATCH", json: body }),
  approve: (id) => req(`/api/invoices/${id}/approve`, { method: "POST" }),
  search: (p) => req("/api/search?" + new URLSearchParams(Object.entries(p).filter(([, v]) => v !== "" && v != null))),
};

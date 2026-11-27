"""End-to-end evaluation on the labeled synthetic dataset, through the real HTTP API.

    python -m eval.run_eval --dataset eval/dataset --out eval/results [--no-stress]

Everything reported is *measured* by this script on that run; nothing is hand-written.
"""
from __future__ import annotations

import argparse
import json
import random
import statistics as st
import time
from collections import Counter, defaultdict
from pathlib import Path

from app.extraction.normalize import amounts_equal, norm_invoice_no

from .server import LiveServer

SCALARS = ["invoice_number", "invoice_date", "supplier_name", "customer_name", "subtotal", "tax", "total", "currency"]
FLAG_CODES = ["TOTAL_MISMATCH", "LINE_AMOUNT_MISMATCH", "SUBTOTAL_MISMATCH", "MISSING_FIELD", "DUPLICATE_INVOICE"]


def field_ok(f: str, got, truth) -> bool:
    if truth is None:
        return got is None
    if got is None:
        return False
    if f == "invoice_number":
        return norm_invoice_no(got) == norm_invoice_no(truth)
    if f in ("supplier_name", "customer_name"):
        return " ".join(str(got).split()).casefold() == " ".join(str(truth).split()).casefold()
    if f in ("subtotal", "tax", "total"):
        return amounts_equal(got, truth, 0.011)
    return got == truth


def _desc(s) -> str:
    return " ".join((s or "").split()).casefold()


def items_f1(got: list[dict], truth: list[dict], min_sim: float = 0.85) -> tuple[int, int, int]:
    """(true_pos, n_got, n_truth).  A line item matches when its amount is equal and its description is
    similar (difflib ratio >= 0.85) - tolerant of single-character OCR noise such as '(box)' -> '{box}'."""
    import difflib
    remaining = list(truth)
    tp = 0
    for i in got:
        for t in remaining:
            if round(i.get("amount") or 0, 2) == round(t.get("amount") or 0, 2) and \
                    difflib.SequenceMatcher(None, _desc(i.get("description")), _desc(t.get("description"))).ratio() >= min_sim:
                remaining.remove(t)
                tp += 1
                break
    return tp, len(got), len(truth)


def pct(a: float, b: float) -> float:
    return round(100.0 * a / b, 1) if b else 0.0


def category(label: dict) -> str:
    k = label["kind"]
    if k in ("scan_pdf", "image"):
        return "scan_poor" if label.get("quality") == "poor" else "scan_ok"
    if k in ("xlsx_summary", "xlsx_form", "csv", "cross_xlsx"):
        return "spreadsheet"
    if k == "corrupt":
        return "corrupt"
    if k == "stress":
        return "stress"
    return "digital_pdf"


def percentile(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round((p / 100) * (len(xs) - 1))))]


def run(dataset: Path, out: Path, stress: bool, workers: int) -> dict:
    labels = json.loads((dataset / "labels.json").read_text())
    files_meta: dict = labels["files"]
    names = sorted(n for n in files_meta if (stress or files_meta[n]["kind"] != "stress"))
    out.mkdir(parents=True, exist_ok=True)

    with LiveServer(workers=workers) as srv:
        sess = srv.session
        # ---- upload in API-sized batches, measure wall-clock end to end
        normal = [n for n in names if files_meta[n]["kind"] != "stress"]
        big = [n for n in names if files_meta[n]["kind"] == "stress"]
        t0 = time.time()
        id_of: dict[str, str] = {}
        for i in range(0, len(normal), 40):
            r = srv.upload([str(dataset / "files" / n) for n in normal[i:i + 40]])
            for a in r["accepted"]:
                id_of[a["filename"]] = a["id"]
            assert not r["rejected"], r["rejected"]
        assert srv.wait_all(1800), "queue did not drain"
        wall_main = time.time() - t0
        t1 = time.time()
        for n in big:
            r = srv.upload([str(dataset / "files" / n)])
            id_of[n] = r["accepted"][0]["id"]
        if big:
            assert srv.wait_all(3600), "stress doc did not finish"
        wall_big = time.time() - t1

        docs: dict[str, dict] = {n: sess.get(srv.url(f"/api/documents/{id_of[n]}")).json() for n in names}

        # ================= document success / failure
        by_cat: dict[str, list[str]] = defaultdict(list)
        for n in names:
            by_cat[category(files_meta[n])].append(n)
        expect_ok = [n for n in names if not files_meta[n].get("expect_fail")]
        expect_fail = [n for n in names if files_meta[n].get("expect_fail")]
        proc_ok = [n for n in expect_ok if docs[n]["status"] in ("completed", "needs_review")]
        hard_fail = [n for n in expect_ok if docs[n]["status"] == "failed"]
        correctly_failed = [n for n in expect_fail if docs[n]["status"] == "failed"]
        crashes = [n for n in names if docs[n].get("error_code") == "internal_error"]
        doc_metrics = {
            "documents_total": len(names),
            "valid_documents": len(expect_ok),
            "processed_successfully": len(proc_ok),
            "success_rate_pct": pct(len(proc_ok), len(expect_ok)),
            "failure_rate_pct": pct(len(hard_fail), len(expect_ok)),
            "failed_valid_documents": hard_fail,
            "corrupt_documents": len(expect_fail),
            "corrupt_handled_gracefully_pct": pct(len(correctly_failed), len(expect_fail)),
            "unexpected_crashes": len(crashes),
            "failure_error_codes": dict(Counter(docs[n]["error_code"] for n in names if docs[n]["status"] == "failed")),
        }

        # ================= extraction accuracy
        fld = defaultdict(lambda: defaultdict(lambda: [0, 0]))     # cat -> field -> [ok, n]
        inv_exact = defaultdict(lambda: [0, 0])
        items_tot = defaultdict(lambda: [0, 0, 0])                  # tp, got, truth
        halluc = defaultdict(lambda: [0, 0])                        # got value where truth is None
        silent = defaultdict(lambda: [0, 0, 0])                     # wrong invoices, flagged, total invoices
        seg_ok = defaultdict(lambda: [0, 0])                        # invoice count correct
        for n in names:
            L = files_meta[n]
            cat = category(L)
            if cat == "corrupt":
                continue
            d = docs[n]
            if d["status"] == "failed":
                # a failed valid document: every labelled field is a miss
                for t in L["invoices"]:
                    for f in SCALARS:
                        fld[cat][f][1] += 1
                    inv_exact[cat][1] += 1
                    silent[cat][2] += 1
                    silent[cat][0] += 1
                    silent[cat][1] += 1       # a hard failure is surfaced, not silent
                continue
            got = d["invoices"]
            truth = L["invoices"]
            seg_ok[cat][1] += 1
            seg_ok[cat][0] += len(got) == len(truth)
            gmap = {norm_invoice_no(g["invoice_number"]): g for g in got if g["invoice_number"]}
            used = set()
            for idx, t in enumerate(truth):
                g = gmap.get(norm_invoice_no(t["invoice_number"])) if t["invoice_number"] else None
                if g is None and idx < len(got) and got[idx]["id"] not in used:
                    g = got[idx]
                if g is not None:
                    used.add(g["id"])
                oks = []
                for f in SCALARS:
                    ok = field_ok(f, g[f] if g else None, t[f])
                    oks.append(ok)
                    fld[cat][f][1] += 1
                    fld[cat][f][0] += ok
                    if t[f] is None and g is not None and g[f] is not None:
                        halluc[cat][0] += 1
                    if t[f] is None:
                        halluc[cat][1] += 1
                it_ok = False
                if g is not None:
                    tp, ng, nt = items_f1(g["line_items"], t["line_items"])
                    items_tot[cat][0] += tp; items_tot[cat][1] += ng; items_tot[cat][2] += nt
                    it_ok = tp == nt == ng
                else:
                    items_tot[cat][2] += len(t["line_items"])
                exact = all(oks) and it_ok
                inv_exact[cat][1] += 1
                inv_exact[cat][0] += exact
                silent[cat][2] += 1
                if not exact:
                    silent[cat][0] += 1
                    if g is None or g["status"] == "needs_review":
                        silent[cat][1] += 1
        extraction = {}
        for cat in sorted(fld):
            fa = {f: pct(*fld[cat][f]) for f in SCALARS}
            tp, ng, nt = items_tot[cat]
            prec, rec = tp / ng if ng else 0, tp / nt if nt else 0
            extraction[cat] = {
                "field_accuracy_pct": fa,
                "overall_field_accuracy_pct": pct(sum(fld[cat][f][0] for f in SCALARS), sum(fld[cat][f][1] for f in SCALARS)),
                "invoice_exact_match_pct": pct(*inv_exact[cat]),
                "invoice_count_correct_pct": pct(*seg_ok[cat]),
                "line_items": {"precision_pct": round(100 * prec, 1), "recall_pct": round(100 * rec, 1),
                               "f1_pct": round(100 * (2 * prec * rec / (prec + rec)) if prec + rec else 0, 1)},
                "invented_values": {"count": halluc[cat][0], "of_null_fields": halluc[cat][1]},
                "wrong_invoices": silent[cat][0],
                "wrong_invoices_flagged_for_review_pct": pct(silent[cat][1], silent[cat][0]),
                "invoices_evaluated": inv_exact[cat][1],
            }
        tot_ok = sum(fld[c][f][0] for c in fld for f in SCALARS)
        tot_n = sum(fld[c][f][1] for c in fld for f in SCALARS)
        extraction["ALL"] = {"overall_field_accuracy_pct": pct(tot_ok, tot_n),
                             "invoice_exact_match_pct": pct(sum(v[0] for v in inv_exact.values()), sum(v[1] for v in inv_exact.values())),
                             "wrong_invoices": sum(v[0] for v in silent.values()),
                             "wrong_invoices_flagged_pct": pct(sum(v[1] for v in silent.values()), sum(v[0] for v in silent.values())),
                             "invented_values": sum(v[0] for v in halluc.values())}

        # ================= validation flags
        def got_flags(n: str) -> set[str]:
            return {i["code"] for inv in docs[n].get("invoices", []) for i in inv["issues"]}

        def flag_metrics(subset: list[str]) -> dict:
            res = {}
            # duplicate pairs are scored at pair level (whichever copy was processed later is flagged)
            pair_of = {}
            for n in subset:
                if files_meta[n].get("duplicate_of"):
                    pair_of[n] = files_meta[n]["duplicate_of"]
            for code in FLAG_CODES:
                tp = fp = fn = 0
                if code == "DUPLICATE_INVOICE":
                    pairs = [(a, b) for b, a in pair_of.items() if a in docs]
                    in_pair = {x for p in pairs for x in p}
                    for a, b in pairs:
                        if code in got_flags(a) | got_flags(b):
                            tp += 1
                        else:
                            fn += 1
                    fp = sum(1 for n in subset if n not in in_pair and code in got_flags(n))
                else:
                    for n in subset:
                        exp, got = code in files_meta[n]["expected_flags"], code in got_flags(n)
                        tp += exp and got; fn += exp and not got; fp += (not exp) and got
                p = tp / (tp + fp) if tp + fp else 1.0
                r = tp / (tp + fn) if tp + fn else 1.0
                res[code] = {"tp": tp, "fp": fp, "fn": fn, "precision_pct": round(100 * p, 1), "recall_pct": round(100 * r, 1)}
            return res

        usable = [n for n in names if category(files_meta[n]) not in ("corrupt", "stress") and docs[n]["status"] != "failed"]
        not_poor = [n for n in usable if category(files_meta[n]) in ("digital_pdf", "spreadsheet")]
        clean_docs = [n for n in names if files_meta[n]["kind"] in ("digital_pdf", "multi_invoice_pdf", "multi_page_pdf", "xlsx_summary",
                                                                      "xlsx_form", "csv") and docs[n]["status"] != "failed"]
        false_review = [n for n in clean_docs if docs[n]["status"] == "needs_review"]
        validation = {
            "flag_metrics_all_documents": flag_metrics(usable),
            "flag_metrics_digital_and_spreadsheet": flag_metrics(not_poor),
            "clean_documents": len(clean_docs),
            "clean_documents_wrongly_sent_to_review": len(false_review),
            "false_review_rate_pct": pct(len(false_review), len(clean_docs)),
            "false_review_examples": false_review[:5],
        }

        # ================= cross verification (PDF<->Excel)
        cc_rows = []
        for cc in labels.get("cross_checks", []):
            a, b = cc["files"]
            if a not in docs or b not in docs or "invoices" not in docs[a] or "invoices" not in docs[b]:
                continue
            found = None
            for inv in docs[a]["invoices"] + docs[b]["invoices"]:
                for x in inv["cross_checks"]:
                    found = x["result"]
            cc_rows.append({"files": cc["files"], "expected": cc["expected"], "got": found,
                            "correct": (found == cc["expected"]) or (found is None and False)})
        cross = {"pairs": len(cc_rows), "correct": sum(r["correct"] for r in cc_rows),
                 "accuracy_pct": pct(sum(r["correct"] for r in cc_rows), len(cc_rows)), "detail": cc_rows}

        # ================= processing time
        timing = {}
        for cat, ns in by_cat.items():
            ms = [docs[n]["processing_ms"] for n in ns if docs[n].get("processing_ms")]
            if ms:
                timing[cat] = {"documents": len(ms), "mean_s": round(st.mean(ms) / 1000, 2), "p50_s": round(percentile(ms, 50) / 1000, 2),
                               "p95_s": round(percentile(ms, 95) / 1000, 2), "max_s": round(max(ms) / 1000, 2)}
        stress_info = None
        for n in big:
            d = docs[n]
            pages = d["page_count"]
            stress_info = {"file": n, "pages": pages, "invoices_found": d["invoice_count"],
                           "invoices_expected": len(files_meta[n]["invoices"]), "processing_s": round((d["processing_ms"] or 0) / 1000, 1),
                           "wall_clock_s": round(wall_big, 1), "pages_per_second": round(pages / max(0.001, (d["processing_ms"] or 1) / 1000), 1),
                           "status": d["status"]}
            # accuracy on the stress doc
            if d["status"] != "failed":
                gm = {norm_invoice_no(g["invoice_number"]): g for g in d["invoices"] if g["invoice_number"]}
                ok = n_f = 0
                for t in files_meta[n]["invoices"]:
                    g = gm.get(norm_invoice_no(t["invoice_number"]))
                    for f in SCALARS:
                        n_f += 1
                        ok += field_ok(f, g[f] if g else None, t[f])
                stress_info["field_accuracy_pct"] = pct(ok, n_f)
        timing["_overall"] = {"main_set_wall_clock_s": round(wall_main, 1), "main_set_documents": len(normal),
                              "throughput_docs_per_min": round(60 * len(normal) / wall_main, 1), "workers": workers}

        # ================= search quality
        search = eval_search(srv, labels, docs, id_of)

        results = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "dataset": {"files": len(names), "seed_info": "eval/generate_dataset.py"},
                   "documents": doc_metrics, "extraction": extraction, "validation": validation, "cross_verification": cross,
                   "timing": timing, "stress_test": stress_info, "search": search}
    (out / "results.json").write_text(json.dumps(results, indent=1))
    return results


def eval_search(srv: LiveServer, labels: dict, docs: dict, id_of: dict) -> dict:
    files = labels["files"]
    rng = random.Random(11)
    fname_of = {v: k for k, v in id_of.items()}
    # corpus facts from ground truth (only successfully processed, non-poor documents)
    sup_docs, num_docs, item_docs = defaultdict(set), {}, defaultdict(set)
    for n, L in files.items():
        if L["kind"] in ("corrupt", "stress") or docs[n]["status"] == "failed" or L.get("quality") == "poor":
            continue
        for inv in L["invoices"]:
            if inv["supplier_name"]:
                sup_docs[inv["supplier_name"]].add(n)
            if inv["invoice_number"] and L["kind"] not in ("duplicate_copy", "cross_xlsx"):
                num_docs.setdefault(inv["invoice_number"], set()).add(n)
            for it in inv["line_items"]:
                key = it["description"].split(" #")[0]
                item_docs[key].add(n)

    def q(text: str, mode: str, limit=10) -> list[str]:
        r = srv.session.get(srv.url("/api/search"), params={"q": text, "mode": mode, "limit": limit}).json()
        return [fname_of.get(x["document"]["id"], "?") for x in r["results"]]

    out: dict = {}
    sups = rng.sample(sorted(sup_docs), min(12, len(sup_docs)))
    nums = rng.sample(sorted(num_docs), min(25, len(num_docs)))
    items = rng.sample(sorted(item_docs), min(12, len(item_docs)))
    first_words = lambda s, k=1: " ".join(s.split()[:k])   # noqa: E731

    def run_set(name: str, queries: list[tuple[str, set[str]]], k: int) -> None:
        for mode in ("keyword", "semantic", "hybrid"):
            hit = prec = rec = 0.0
            for text, rel in queries:
                res = q(text, mode, 10)
                top = res[:k]
                hit += bool(set(top) & rel)
                prec += (len(set(top) & rel) / max(1, len(top)))
                rec += len(set(res) & rel) / max(1, min(len(rel), 10))
            n = max(1, len(queries))
            out.setdefault(name, {"queries": len(queries), f"k": k})[mode] = {
                "hit_rate_pct": round(100 * hit / n, 1), f"precision_at_{k}_pct": round(100 * prec / n, 1),
                "recall_at_10_pct": round(100 * rec / n, 1)}

    run_set("supplier_exact_name", [(s, sup_docs[s]) for s in sups], 5)
    run_set("supplier_paraphrase", [(f"bills from vendor {first_words(s)}", sup_docs[s]) for s in sups], 5)
    run_set("invoice_number_lookup", [(n, num_docs[n]) for n in nums], 1)
    run_set("line_item_description", [(first_words(i, 2).lower(), item_docs[i]) for i in items], 5)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default="eval/dataset")
    ap.add_argument("--out", default="eval/results")
    ap.add_argument("--no-stress", action="store_true")
    ap.add_argument("--workers", type=int, default=2)
    a = ap.parse_args()
    res = run(Path(a.dataset), Path(a.out), not a.no_stress, a.workers)
    print(json.dumps(res, indent=1))

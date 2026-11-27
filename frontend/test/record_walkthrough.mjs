// Records a captioned screen walkthrough of the running application (UI + real backend + real OCR).
//   cd frontend && node test/record_walkthrough.mjs     ->  demo/walkthrough.webm
import { chromium } from "playwright";
import { spawn } from "node:child_process";
import { mkdtempSync, mkdirSync, renameSync, readdirSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";

const root = path.resolve(import.meta.dirname, "..", "..");
const backend = path.join(root, "backend");
const F = (...n) => n.map((f) => path.join(backend, "eval/dataset/files", f));
const port = 8766, base = `http://127.0.0.1:${port}`;
const outDir = path.join(root, "demo"); const tmp = mkdtempSync(path.join(tmpdir(), "rec-"));

const server = spawn("python3", ["-m", "uvicorn", "app.main:app", "--port", String(port), "--log-level", "warning"], {
  cwd: backend, env: { ...process.env, DATA_DIR: mkdtempSync(path.join(tmpdir(), "docintel-demo-")), WORKERS: "2", CORS_ORIGINS: base }, stdio: "inherit" });
process.on("exit", () => server.kill("SIGTERM"));
for (let i = 0; i < 100; i++) { try { if ((await fetch(base + "/api/health")).ok) break; } catch {} await new Promise((r) => setTimeout(r, 150)); }

const browser = await chromium.launch();
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, recordVideo: { dir: tmp, size: { width: 1280, height: 800 } } });
const page = await ctx.newPage();
const wait = (ms) => page.waitForTimeout(ms);
const cap = async (text, ms = 3200) => {
  await page.evaluate((t) => {
    let el = document.getElementById("__cap");
    if (!el) { el = document.createElement("div"); el.id = "__cap"; el.style.cssText = "position:fixed;left:50%;bottom:22px;transform:translateX(-50%);max-width:880px;z-index:99999;background:rgba(15,18,24,.92);color:#fff;padding:12px 20px;border-radius:10px;font:600 17px/1.4 system-ui,sans-serif;text-align:center;box-shadow:0 6px 24px rgba(0,0,0,.35);pointer-events:none"; document.body.appendChild(el); }
    el.textContent = t;
  }, text);
  await wait(ms);
};
const row = (n) => page.locator("tbody tr", { hasText: n });
const search = () => page.getByRole("button", { name: "Search", exact: true }).nth(1);

try {
  await page.goto(base); await page.getByRole("heading", { name: "Documents" }).waitFor();
  await cap("DocIntel — AI-powered document intelligence: upload, extract, validate, search.", 3800);

  await cap("Upload many files at once: digital PDF, scans, photos, Excel, CSV — even a corrupted file.", 2500);
  await page.getByTestId("file-input").setInputFiles(F("004_digital_C.pdf", "015_multipage_B.pdf", "003_image_poor.png", "023_matherror_total.pdf",
    "005_summary.xlsx", "006_flat.csv", "032_dup_a.pdf", "033_dup_b.pdf", "018_pair_pdf.pdf", "019_pair_sheet.xlsx", "024_corrupt_garbage.xlsx"));
  await cap("Files are processed in the background — progress updates live (OCR runs only where a page has no text layer).", 2500);
  await page.waitForFunction(() => !/Queued|Processing/.test(document.querySelector("tbody")?.innerText || "Queued"), null, { timeout: 120000 });
  await cap("Done. Clean documents are Completed; anything uncertain is routed to Needs review; broken files Failed — without crashing the batch.", 4500);

  await row("023_matherror_total.pdf").click();
  await cap("Open an invoice: structured fields, per-field confidence dots, and the evidence each value came from.", 3600);
  await cap("Validation caught that subtotal + tax ≠ total. Nothing was guessed or 'fixed' silently.", 3600);
  const v = async (f) => Number(await page.locator(`[data-field=${f}]`).inputValue());
  const fixed = ((await v("subtotal")) + (await v("tax"))).toFixed(2);
  await page.locator("[data-field=total]").click(); await page.locator("[data-field=total]").fill(""); await page.locator("[data-field=total]").pressSequentially(fixed, { delay: 90 });
  await cap("A reviewer corrects the total…", 1800);
  await page.getByRole("button", { name: "Save corrections" }).click();
  await page.getByText("Correction history").waitFor(); await cap("…the invoice is re-validated instantly, and every change is kept in an audit trail.", 3800);
  await page.getByRole("button", { name: "Approve" }).click(); await wait(900);
  await page.getByRole("button", { name: "← Back" }).click(); await wait(600);

  await row("003_image_poor.png").click();
  await cap("A poor-quality photo: OCR confidence is low, so the system flags it for review instead of trusting it.", 4200);
  await page.getByRole("button", { name: "← Back" }).click(); await wait(500);

  await row("018_pair_pdf.pdf").click();
  await cap("Cross-verification: this PDF invoice disagrees with the Excel ledger row for the same invoice number.", 4800);
  await page.getByRole("button", { name: "← Back" }).click(); await wait(500);

  await row("033_dup_b.pdf").click();
  await cap("Duplicate detection: the same invoice arrived twice (different layout) — the newer copy is flagged.", 4200);
  await page.getByRole("button", { name: "← Back" }).click(); await wait(500);

  await row("024_corrupt_garbage.xlsx").click();
  await cap("A corrupted file fails with a clear reason and can be reprocessed from here or in bulk via the API.", 3800);
  await page.getByRole("button", { name: "← Back" }).click(); await wait(400);

  await page.getByRole("button", { name: /^Review/ }).click();
  await cap("The manual-review queue lists every invoice that needs a human, with the reason codes.", 4000);

  await page.getByRole("button", { name: "Search", exact: true }).first().click();
  await page.getByLabel("Search query").click(); await page.getByLabel("Search query").pressSequentially("Sterling", { delay: 110 });
  await search().click(); await page.getByText(/\d+ result/).waitFor();
  await cap("Keyword search over all extracted text, with highlighted matches.", 3400);
  await page.getByLabel("Search query").fill(""); await page.getByLabel("Search query").pressSequentially("bills from vendor Sterling", { delay: 80 });
  await page.getByLabel("Search mode").selectOption("semantic"); await search().click(); await wait(900);
  await cap("Semantic search understands paraphrases: 'bills from vendor' finds invoices from that supplier.", 4000);
  await page.getByLabel("Search query").fill(""); await page.getByLabel("Supplier filter").fill("Orion"); await search().click(); await wait(900);
  await cap("…and structured filters: supplier, customer, currency, date and amount ranges, review status.", 3800);
  await cap("Thanks for watching — see the README for setup, the evaluation report for measured accuracy.", 3200);
} finally {
  await ctx.close(); await browser.close(); server.kill("SIGTERM");
  const vid = readdirSync(tmp).find((f) => f.endsWith(".webm"));
  if (vid) renameSync(path.join(tmp, vid), path.join(outDir, "walkthrough.webm"));
}

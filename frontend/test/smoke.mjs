// Browser smoke test: starts the real backend (serving the built UI) and drives it with Playwright.
//   node build.mjs && node test/smoke.mjs        (set SHOTS=dir to save screenshots)
import { chromium } from "playwright";
import { spawn } from "node:child_process";
import { mkdtempSync, mkdirSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import assert from "node:assert/strict";

const root = path.resolve(import.meta.dirname, "..", "..");
const backend = path.join(root, "backend");
const files = (...n) => n.map((f) => path.join(backend, "eval/dataset/files", f));
const port = 8765, base = `http://127.0.0.1:${port}`;
const shots = process.env.SHOTS; if (shots) mkdirSync(shots, { recursive: true });
const shot = async (page, name) => shots && page.screenshot({ path: path.join(shots, name + ".png"), fullPage: true });

const server = spawn("python3", ["-m", "uvicorn", "app.main:app", "--port", String(port), "--log-level", "warning"], {
  cwd: backend, env: { ...process.env, DATA_DIR: mkdtempSync(path.join(tmpdir(), "docintel-ui-")), WORKERS: "2", CORS_ORIGINS: base }, stdio: "inherit",
});
const stop = () => server.kill("SIGTERM");
process.on("exit", stop);

for (let i = 0; i < 100; i++) { try { if ((await fetch(base + "/api/health")).ok) break; } catch {} await new Promise((r) => setTimeout(r, 150)); }

const browser = await chromium.launch();
const page = await (await browser.newContext({ viewport: { width: 1280, height: 900 }, deviceScaleFactor: 1 })).newPage();
const problems = [];
page.on("pageerror", (e) => problems.push("pageerror: " + e.message));
page.on("console", (m) => m.type() === "error" && problems.push("console: " + m.text()));

try {
  await page.goto(base);
  await page.getByRole("heading", { name: "Documents" }).waitFor();
  assert.match(await page.title(), /DocIntel/);

  // ---- upload several files of different types
  await page.getByTestId("file-input").setInputFiles(files("004_digital_C.pdf", "023_matherror_total.pdf", "003_image_poor.png", "005_summary.xlsx", "024_corrupt_garbage.xlsx"));
  await page.getByText("5 file(s) queued").waitFor();
  await page.waitForFunction(() => !/Queued|Processing/.test(document.querySelector("tbody")?.innerText || "Queued"), null, { timeout: 90000 });
  await shot(page, "01-documents");
  const rows = page.locator("tbody tr");
  assert.equal(await rows.count(), 5);
  const row = (name) => page.locator("tbody tr", { hasText: name });
  await row("004_digital_C.pdf").getByText("Completed").waitFor();
  await row("023_matherror_total.pdf").getByText("Needs review").waitFor();
  await row("024_corrupt_garbage.xlsx").getByText("Failed").waitFor();
  assert.ok(await row("024_corrupt_garbage.xlsx").getByText("corrupt_file").count());

  // ---- inspect + correct the invoice with the wrong total
  await row("023_matherror_total.pdf").click();
  await page.getByRole("list", { name: "Validation issues" }).getByText("TOTAL_MISMATCH").waitFor();
  await shot(page, "02-detail-issue");
  const val = async (f) => Number(await page.locator(`[data-field=${f}]`).inputValue());
  const fixed = (await val("subtotal") + await val("tax")).toFixed(2);
  await page.locator("[data-field=total]").fill(fixed);
  await page.getByRole("button", { name: "Save corrections" }).click();
  await page.getByText("TOTAL_MISMATCH").waitFor({ state: "detached" });
  await page.locator(".badge", { hasText: "Valid" }).first().waitFor();
  await page.getByText("Correction history").waitFor();
  await shot(page, "03-corrected");
  await page.getByRole("button", { name: "Approve" }).click();
  await page.getByRole("button", { name: /Approved/ }).waitFor();

  // ---- failed doc: reprocess control is offered, history visible
  await page.getByRole("button", { name: "← Back" }).click();
  await row("024_corrupt_garbage.xlsx").click();
  await page.getByRole("button", { name: "Reprocess" }).waitFor();
  await page.getByText("Processing history").waitFor();
  await shot(page, "04-failed-detail");
  await page.getByRole("button", { name: "← Back" }).click();

  // ---- review queue
  await page.getByRole("button", { name: /^Review/ }).click();
  await page.getByRole("heading", { name: "Manual review queue" }).waitFor();
  await shot(page, "05-review");

  // ---- search
  await page.getByRole("button", { name: "Search", exact: true }).first().click();
  await page.getByLabel("Search query").fill("invoice");
  await page.getByRole("button", { name: "Search", exact: true }).nth(1).click();
  await page.getByText(/\d+ result\(s\)/).waitFor();
  assert.ok((await page.locator(".result").count()) > 0);
  await page.getByLabel("Search query").fill("");
  await page.getByLabel("Supplier filter").fill("Sterling");
  await page.getByRole("button", { name: "Search", exact: true }).nth(1).click();
  await page.locator(".result", { hasText: "004_digital_C.pdf" }).waitFor();
  await shot(page, "06-search");

  // ---- mobile layout has no horizontal scroll
  await page.setViewportSize({ width: 390, height: 800 });
  await page.getByRole("button", { name: "Documents" }).click();
  await page.waitForTimeout(300);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  assert.ok(overflow <= 1, "horizontal overflow on mobile: " + overflow);
  await shot(page, "07-mobile");

  assert.deepEqual(problems, [], "browser errors: " + problems.join("; "));
  console.log("UI smoke test passed");
} catch (e) {
  await shot(page, "FAILED");
  console.error(e); process.exitCode = 1;
} finally { await browser.close(); stop(); }

// Bundles the React app with esbuild into ./dist (no framework runtime required).
import { build, context } from "esbuild";
import { cpSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";

const watch = process.argv.includes("--watch");
const serve = process.argv.includes("--serve");
const apiBase = process.env.API_BASE ?? "";          // "" = same origin (backend serves the UI)

mkdirSync("dist", { recursive: true });
const html = readFileSync("src/index.html", "utf8");
writeFileSync("dist/index.html", html);
cpSync("src/styles.css", "dist/styles.css");

const options = {
  entryPoints: ["src/main.jsx"],
  bundle: true,
  minify: !watch,
  sourcemap: watch,
  outfile: "dist/app.js",
  jsx: "automatic",
  target: ["es2020"],
  define: { "process.env.NODE_ENV": JSON.stringify(watch ? "development" : "production"), __API_BASE__: JSON.stringify(apiBase) },
  logLevel: "info",
};

if (watch) {
  const ctx = await context(options);
  await ctx.watch();
  if (serve) { const { port } = await ctx.serve({ servedir: "dist", port: 3000 }); console.log("http://localhost:" + port); }
} else {
  await build(options);
}

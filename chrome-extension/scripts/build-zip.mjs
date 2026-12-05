// Builds the upload zip for the Chrome Web Store.
//   node scripts/build-zip.mjs [output.zip]
// Packs only what the extension needs at runtime (no tests, scripts or
// docs). Uses the system zip tool: `zip` on macOS/Linux, PowerShell's
// Compress-Archive on Windows.
import { execFileSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const { version } = JSON.parse(readFileSync(join(root, "manifest.json"), "utf8"));
const out = resolve(process.argv[2] ?? join(root, "dist", `scribe-chrome-${version}.zip`));

const RUNTIME = [
  "manifest.json",
  "background.js",
  "content.js",
  "sidepanel.html",
  "sidepanel.css",
  "sidepanel.js",
  "lib",
  "overlay.js",
  "icons",
];

const stage = mkdtempSync(join(tmpdir(), "scribe-zip-"));
try {
  for (const item of RUNTIME) cpSync(join(root, item), join(stage, item), { recursive: true });
  mkdirSync(dirname(out), { recursive: true });
  if (existsSync(out)) rmSync(out);
  if (process.platform === "win32") {
    execFileSync("powershell", [
      "-NoProfile",
      "-Command",
      `Compress-Archive -Path '${stage}\\*' -DestinationPath '${out}'`,
    ]);
  } else {
    execFileSync("zip", ["-r", "-X", "-q", out, "."], { cwd: stage });
  }
  console.log(`Wrote ${out}`);
} finally {
  rmSync(stage, { recursive: true, force: true });
}

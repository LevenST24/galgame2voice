import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const repoRoot = path.resolve(__dirname, "..");

function parseSemver(version) {
  const cleaned = String(version).trim().replace(/^[\^~>=<=\s]+/, "");
  const match = cleaned.match(/^(\d+)\.(\d+)\.(\d+)/);
  assert.ok(match, `Expected valid semver version, got: ${version}`);
  return [Number(match[1]), Number(match[2]), Number(match[3])];
}

function isAtLeast(actual, minimum) {
  for (let i = 0; i < 3; i += 1) {
    if (actual[i] > minimum[i]) return true;
    if (actual[i] < minimum[i]) return false;
  }
  return true;
}

test("frontend/package.json pins vite >= 6.4.6 (GHSA-p4f5-76q4-ffq7)", () => {
  const pkgPath = path.join(repoRoot, "frontend", "package.json");
  const pkg = JSON.parse(fs.readFileSync(pkgPath, "utf8"));
  const viteRange = pkg.devDependencies?.vite ?? pkg.dependencies?.vite;
  assert.ok(viteRange, "Expected vite in frontend/package.json dependencies");

  const parsed = parseSemver(viteRange);
  assert.ok(
    isAtLeast(parsed, [6, 4, 6]),
    `Expected vite range >= 6.4.6, got ${viteRange}`
  );
});

test("frontend/package-lock.json locks vite >= 6.4.6 (GHSA-p4f5-76q4-ffq7)", () => {
  const lockPath = path.join(repoRoot, "frontend", "package-lock.json");
  const lock = JSON.parse(fs.readFileSync(lockPath, "utf8"));
  const lockedVersion = lock.packages?.["node_modules/vite"]?.version;
  assert.ok(
    lockedVersion,
    "Expected node_modules/vite entry in frontend/package-lock.json"
  );

  const parsed = parseSemver(lockedVersion);
  assert.ok(
    isAtLeast(parsed, [6, 4, 6]),
    `Expected locked vite version >= 6.4.6, got ${lockedVersion}`
  );
});

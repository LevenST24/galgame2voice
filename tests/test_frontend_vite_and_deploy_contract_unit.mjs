import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const VITE_CONFIG_PATH = fileURLToPath(new URL('../frontend/vite.config.js', import.meta.url));
const DEPLOY_SCRIPT_PATH = fileURLToPath(new URL('../frontend/deploy.mjs', import.meta.url));

test('frontend/vite.config.js defines /static/ base, dist outDir, and backend proxy paths', () => {
  const src = fs.readFileSync(VITE_CONFIG_PATH, 'utf8');
  assert.match(src, /base:\s*['"]\/static\/['"]/);
  assert.match(src, /outDir:\s*['"]dist['"]/);
  assert.match(src, /['"]\/api['"]:\s*['"]http:\/\/127\.0\.0\.1:8080['"]/);
  assert.match(src, /['"]\/audio['"]:\s*['"]http:\/\/127\.0\.0\.1:8080['"]/);
  assert.match(src, /['"]\/ai['"]:\s*['"]http:\/\/127\.0\.0\.1:8080['"]/);
});

test('frontend/deploy.mjs enforces safety invariants for static deployment', () => {
  const src = fs.readFileSync(DEPLOY_SCRIPT_PATH, 'utf8');

  // Preserves characters directory
  assert.match(src, /const PRESERVED_DIRS = new Set\(\[[\s\S]*?'characters'[\s\S]*?\]\)/);
  assert.match(src, /if \(PRESERVED_DIRS\.has\(entry\)\)/);

  // Cleans assets directory
  assert.match(src, /if \(entry === 'assets'\)[\s\S]*?rmSync\(targetPath,\s*\{\s*recursive:\s*true,\s*force:\s*true\s*\}\)/);

  // Protects dot-files
  assert.match(src, /if \(entry\.startsWith\('\.'\)\)/);

  // Checks realpathSync containment under project root
  assert.match(src, /const realTarget = realpathSync\(target\);/);
  assert.match(src, /const realRoot = realpathSync\(projectRoot\);/);
  assert.match(src, /realTarget !== realRoot && !realTarget\.startsWith\(realRoot \+ sep\)/);
});

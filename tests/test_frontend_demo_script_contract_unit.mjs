import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, existsSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { normalizePortrait } from '../frontend/src/sprite_state.js';
import { computeFraming, FRAMING } from '../frontend/src/adv/sprite_layers.js';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const FRONTEND = join(ROOT, 'frontend');
const DEMO_DIR = join(FRONTEND, 'public', 'demo');

function resolveDemoStaticPath(staticPath) {
  assert.ok(staticPath.startsWith('/static/demo/'), `Expected /static/demo/ prefix, got: ${staticPath}`);
  return join(DEMO_DIR, staticPath.slice('/static/demo/'.length));
}

test('demo script.json references match demo sprites and audio files', () => {
  const script = JSON.parse(readFileSync(join(DEMO_DIR, 'script.json'), 'utf8'));

  // Background variants
  for (const bgPath of Object.values(script.background?.variants || {})) {
    assert.ok(existsSync(resolveDemoStaticPath(bgPath)), `Missing background asset: ${bgPath}`);
  }

  // Sprites
  const referencedSprites = new Set();
  for (const costumeSprites of Object.values(script.portrait?.sprites || {})) {
    for (const entry of Object.values(costumeSprites)) {
      const diskPath = resolveDemoStaticPath(entry.file);
      assert.ok(existsSync(diskPath), `Missing sprite asset: ${entry.file}`);
      referencedSprites.add(entry.file.split('/').pop());
    }
  }
  const actualSprites = readdirSync(join(DEMO_DIR, 'sprites')).filter(f => f.endsWith('.webp'));
  assert.deepEqual([...referencedSprites].sort(), actualSprites.sort());

  // Audio lines
  const referencedAudio = new Set();
  const faceKeys = new Set(Object.keys(script.portrait?.faces || {}));
  for (const line of script.lines || []) {
    for (const chunk of line.audio?.chunks || []) {
      if (chunk.audio_url) {
        const diskPath = resolveDemoStaticPath(chunk.audio_url);
        assert.ok(existsSync(diskPath), `Missing audio asset: ${chunk.audio_url}`);
        referencedAudio.add(chunk.audio_url.split('/').pop());
      }
    }
    if (line.act?.face) {
      assert.ok(faceKeys.has(line.act.face), `Unknown face in line ${line.index}: ${line.act.face}`);
    }
  }
  const actualAudio = readdirSync(join(DEMO_DIR, 'audio')).filter(f => f.endsWith('.mp3'));
  assert.deepEqual([...referencedAudio].sort(), actualAudio.sort());
});

test('Shiori’s dialogue portrait includes her head and shoulders without shrinking the stage sprite', () => {
  const { portrait } = JSON.parse(readFileSync(join(DEMO_DIR, 'script.json'), 'utf8'));
  const model = normalizePortrait(portrait);
  const costume = model.costumes.find(c => c.id === model.defaultCostume);
  const rect = costume.faceRect;

  // All five expressions share one drawing. The 450u-wide window starts at
  // y=696u, so only 384u of its 404u height are visible on the 1080u stage.
  const bottom = rect.y + rect.width * (1080 - 696) / 450;
  assert.ok(bottom >= 560, `crop ends at source y=${bottom}, above Shiori's shoulders`);
  assert.ok(rect.y <= 115 && rect.x <= 240 && rect.x + rect.width >= 620, 'keep the crown and hair in frame');

  const sprite = model.sprites[costume.id].gentle;
  const { stageStyle, anchor } = computeFraming(costume, sprite.width, sprite.height);
  assert.equal(stageStyle.width, `calc(${sprite.width} * var(--u))`);
  assert.deepEqual(anchor, { x: FRAMING.centerX, y: FRAMING.headTopY });
});

test('frontend jsconfig.json and package.json invariants', () => {
  const jsconfig = JSON.parse(readFileSync(join(FRONTEND, 'jsconfig.json'), 'utf8'));
  assert.equal(jsconfig.compilerOptions?.checkJs, true);
  assert.equal(jsconfig.compilerOptions?.noEmit, true);
  assert.ok(Array.isArray(jsconfig.include) && jsconfig.include.length > 0);
  for (const relPath of jsconfig.include) {
    assert.ok(existsSync(join(FRONTEND, relPath)), `jsconfig include missing on disk: ${relPath}`);
  }

  const pkg = JSON.parse(readFileSync(join(FRONTEND, 'package.json'), 'utf8'));
  assert.equal(pkg.type, 'module');
  assert.equal(pkg.scripts?.test, 'node run_tests.mjs');
  assert.equal(pkg.scripts?.typecheck, 'tsc -p jsconfig.json');
  assert.equal(pkg.scripts?.build, 'vite build');
});

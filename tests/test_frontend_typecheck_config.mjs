import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const FRONTEND_DIR = fileURLToPath(new URL('../frontend', import.meta.url));
const JSCONFIG_PATH = path.join(FRONTEND_DIR, 'jsconfig.json');
const PACKAGE_JSON_PATH = path.join(FRONTEND_DIR, 'package.json');

const EXPECTED_CORE_FILES = [
  ...['actions', 'adv_app', 'background', 'backlog', 'bg_controller', 'bg_panel', 'choice_overlay', 'config_panel', 'demo_runner', 'graphemes', 'line_favorites', 'line_player', 'paginate',
    'portrait_cache', 'quick_menu', 'replay', 'settings', 'shortcuts', 'sprite', 'sprite_fx', 'stage', 'stage_notice', 'staging', 'textbox',
    'title', 'title_hook', 'transitions', 'turn_telemetry'].map(name => `src/adv/${name}.js`),
  ...['ai', 'api', 'audio_player', 'audio_request', 'auth', 'cache', 'chat_backup'].map(name => `src/${name}.js`),
  ...['audio_player_ui', 'behavior_schema', 'behavior_sections', 'behavior_settings', 'character_import_ui', 'config_recovery', 'engine_directory', 'engine_recovery', 'engine_settings', 'global_settings',
    'line_audio_recovery', 'memory_settings', 'provider_recovery', 'provider_settings', 'session_backup', 'settings_center',
    'settings_draft_store', 'telemetry_settings', 'turn_reply_identity', 'update_manager', 'voice_catalog', 'voice_custom', 'voice_settings']
    .map(name => `src/controllers/${name}.js`),
  ...['conversation', 'main', 'model_badge', 'request', 'session_api', 'session_data', 'session_sync', 'settings', 'settings_ui',
    'sprite_state', 'store', 'tar_pack', 'ui', 'voice'].map(name => `src/${name}.js`),
];

test('frontend/jsconfig.json enables checkJs + noEmit and covers all 72 checked modules with // @ts-check', () => {
  assert.equal(EXPECTED_CORE_FILES.length, 72);
  assert.equal(fs.existsSync(JSCONFIG_PATH), true, 'frontend/jsconfig.json must exist');
  const jsconfig = JSON.parse(fs.readFileSync(JSCONFIG_PATH, 'utf8'));
  assert.equal(jsconfig?.compilerOptions?.checkJs, true);
  assert.equal(jsconfig?.compilerOptions?.noEmit, true);
  assert.equal(jsconfig?.compilerOptions?.strictNullChecks, true);
  assert.equal(Array.isArray(jsconfig?.include), true);
  for (const relPath of EXPECTED_CORE_FILES) {
    assert.equal(jsconfig.include.includes(relPath), true, `jsconfig.include must contain ${relPath}`);
    const fullPath = path.join(FRONTEND_DIR, relPath);
    assert.equal(fs.existsSync(fullPath), true, `${relPath} must exist on disk`);
    const head = fs.readFileSync(fullPath, 'utf8').split(/\r?\n/, 5).join('\n');
    assert.match(head, /^\/\/ @ts-check\b/m, `${relPath} must start with // @ts-check`);
  }
  const pkg = JSON.parse(fs.readFileSync(PACKAGE_JSON_PATH, 'utf8'));
  assert.equal(pkg?.scripts?.typecheck, 'tsc -p jsconfig.json');
  assert.equal(pkg?.devDependencies?.typescript, '5.9.3');
});

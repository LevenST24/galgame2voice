import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  DEFAULT_CONCURRENCY,
  EXCLUDED_TESTS,
  TEMP_TEST_PREFIX_RE,
  discoverFrontendTests,
  resolveTestConcurrency,
  runFrontendTests,
  runFrontendTestsParallel,
} from '../frontend/run_tests.mjs';

const PACKAGE_JSON_PATH = fileURLToPath(new URL('../frontend/package.json', import.meta.url));

test('frontend/package.json scripts.test uses run_tests.mjs instead of hardcoded test list', () => {
  const pkg = JSON.parse(fs.readFileSync(PACKAGE_JSON_PATH, 'utf8'));
  assert.equal(pkg.scripts.test, 'node run_tests.mjs');
  assert.equal(pkg.scripts.test.includes('../tests/test_'), false);
  assert.equal(Object.isFrozen(EXCLUDED_TESTS), true);
  assert.equal(TEMP_TEST_PREFIX_RE instanceof RegExp, true);
});

function withTempTests(names, fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'g2v-test-par-'));
  for (const name of names) fs.writeFileSync(path.join(dir, name), '// stub\n');
  return Promise.resolve(fn(dir)).finally(() => fs.rmSync(dir, { recursive: true, force: true }));
}

test('discoverFrontendTests discovers top-level test files in ASCII order and excludes helpers and temp files', () =>
  withTempTests(['test_b.mjs', 'test_a.js', 'test_c.mjs', 'helper.mjs', 'README.md', 'test_zz_temp.mjs', '_probe_foo.mjs',
    'temp_bar.mjs', 'debug_baz.js', 'scratch_qux.mjs'], (dir) => {
    fs.mkdirSync(path.join(dir, 'helpers'), { recursive: true });
    fs.writeFileSync(path.join(dir, 'helpers', 'test_nested.mjs'), '// nested stub\n', 'utf8');
    assert.deepEqual(discoverFrontendTests(dir), ['test_a.js', 'test_b.mjs', 'test_c.mjs']);
    assert.deepEqual(discoverFrontendTests(dir, { excluded: { 'test_b.mjs': 'reason' } }), ['test_a.js', 'test_c.mjs']);
    assert.deepEqual(discoverFrontendTests(dir, { excluded: new Set(['test_a.js']) }), ['test_b.mjs', 'test_c.mjs']);
  }));

test('runFrontendTests propagates child process exit code and short-circuits on failure', () =>
  withTempTests(['test_b.mjs', 'test_a.js', 'test_c.mjs'], (testsDir) => {
    const invokedFail = [], errors = [];
    const failResult = runFrontendTests({
      testsDir, log: () => {}, errorLog: (msg) => errors.push(msg),
      spawn: (cmd, args) => {
        const base = path.basename(args[0]);
        invokedFail.push(base);
        return { status: base === 'test_b.mjs' ? 1 : 0, signal: null, error: null };
      },
    });
    assert.deepEqual(failResult, { ok: false, total: 3, passed: 1, failedFile: 'test_b.mjs', exitCode: 1 });
    assert.deepEqual(invokedFail, ['test_a.js', 'test_b.mjs']);
    assert.equal(errors.some((msg) => msg.includes('[frontend-test] FAILED (2/3): test_b.mjs (exit 1)')), true);

    const invokedPass = [], logs = [];
    const passResult = runFrontendTests({
      testsDir, log: (msg) => logs.push(msg), errorLog: () => {},
      spawn: (_cmd, args) => { invokedPass.push(path.basename(args[0])); return { status: 0, signal: null, error: null }; },
    });
    assert.deepEqual(passResult, { ok: true, total: 3, passed: 3, failedFile: null, exitCode: 0 });
    assert.deepEqual(invokedPass, ['test_a.js', 'test_b.mjs', 'test_c.mjs']);
    assert.equal(logs.some((msg) => msg.includes('[frontend-test] PASSED 3/3 test files.')), true);
  }));

test('discoverFrontendTests scans real tests/ directory and includes core tests without helpers', () => {
  const files = discoverFrontendTests();
  assert.equal(files.length >= 62, true, `expected >= 62 test files, got ${files.length}`);
  assert.equal(files.includes('test_adv_main.mjs'), true);
  assert.equal(files.includes('test_frontend_test_discovery.mjs'), true);
  assert.equal(files.includes('adv_dom.mjs'), false);
  assert.equal(files.includes('turn_reply_roundtrip.mjs'), false);
  for (const name of files) {
    assert.match(name, /^test_.*\.(?:mjs|js)$/);
    assert.equal(TEMP_TEST_PREFIX_RE.test(name), false);
  }
  assert.deepEqual(files, [...files].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0)));
});
function makeFakeSpawn(onSpawn) {
  return (_cmd, args, opts) => {
    assert.deepEqual(opts.stdio, ['ignore', 'pipe', 'pipe']);
    let timer;
    const base = path.basename(args[0]);
    const child = Object.assign(new EventEmitter(), {
      stdout: new EventEmitter(),
      stderr: new EventEmitter(),
      kill: () => {
        clearTimeout(timer);
        child.stdout.emit('data', Buffer.from(`noise ${base}\n`));
        child.stderr.emit('data', Buffer.from(`noise ${base}\n`));
        child.emit('close', null, 'SIGTERM');
      },
    });
    timer = onSpawn(base, child);
    return child;
  };
}

test('resolveTestConcurrency clamps 1..8 and falls back to DEFAULT_CONCURRENCY', () => {
  const prev = process.env.G2V_TEST_CONCURRENCY;
  try {
    assert.equal(DEFAULT_CONCURRENCY, 4);
    for (const [v, exp] of [['', 4], ['0', 4], ['abc', 4], ['1', 1], ['3', 3], ['99', 8]]) assert.equal(resolveTestConcurrency(v), exp);
    process.env.G2V_TEST_CONCURRENCY = '2';
    assert.equal(resolveTestConcurrency(), 2);
  } finally {
    if (prev === undefined) delete process.env.G2V_TEST_CONCURRENCY;
    else process.env.G2V_TEST_CONCURRENCY = prev;
  }
});

test('runFrontendTestsParallel enforces bounded concurrency and runs all test files', () =>
  withTempTests(['test_01.mjs', 'test_02.mjs', 'test_03.mjs', 'test_04.mjs', 'test_05.mjs', 'test_06.mjs'], async (dir) => {
    let inFlight = 0, maxInFlight = 0;
    const logs = [];
    const result = await runFrontendTestsParallel({
      testsDir: dir, concurrency: 3, log: (m) => logs.push(m), errorLog: () => {}, writeStdout: () => {}, writeStderr: () => {},
      spawnAsync: makeFakeSpawn((_n, c) => {
        maxInFlight = Math.max(maxInFlight, ++inFlight);
        return setTimeout(() => { inFlight -= 1; c.emit('close', 0, null); }, 15);
      }),
    });
    assert.deepEqual([result.ok, result.total, result.passed, maxInFlight], [true, 6, 6, 3]);
    assert.equal(logs.some((m) => m.includes('[frontend-test] All 6 test files passed.')), true);
  }));

test('runFrontendTestsParallel isolates output, reports failing file, and cancels pending files', () =>
  withTempTests(['test_a.mjs', 'test_b.mjs', 'test_c.mjs', 'test_d.mjs', 'test_e.mjs'], async (dir) => {
    const started = [], errors = [];
    let out = '', err = '';
    const result = await runFrontendTestsParallel({
      testsDir: dir, concurrency: 2, log: () => {}, errorLog: (m) => errors.push(m), writeStdout: (t) => { out += t; }, writeStderr: (t) => { err += t; },
      spawnAsync: makeFakeSpawn((name, c) => {
        started.push(name);
        if (name !== 'test_b.mjs') return setTimeout(() => c.emit('close', 0, null), 120);
        return setTimeout(() => { c.stdout.emit('data', 'out from test_b\n'); c.stderr.emit('data', 'AssertionError: boom in test_b\n'); c.emit('close', 1, null); }, 10);
      }),
    });
    assert.deepEqual([result.ok, result.failedFile, result.exitCode], [false, 'test_b.mjs', 1]);
    assert.equal(out.includes('out from test_b') && !out.includes('noise '), true);
    assert.equal(err.includes('AssertionError: boom in test_b') && !err.includes('noise '), true);
    assert.equal(errors.some((m) => m.includes('[frontend-test] FAILED (2/5): test_b.mjs (exit 1)')), true);
    assert.equal(started.includes('test_d.mjs') || started.includes('test_e.mjs'), false);
  }));

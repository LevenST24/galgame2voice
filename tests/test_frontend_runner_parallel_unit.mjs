import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {
  DEFAULT_CONCURRENCY,
  TEMP_TEST_PREFIX_RE,
  discoverFrontendTests,
  resolveTestConcurrency,
  runFrontendTestsParallel,
} from '../frontend/run_tests.mjs';

function withTempTests(names, fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'g2v-runner-unit-'));
  for (const name of names) {
    fs.writeFileSync(path.join(dir, name), '// stub\n', 'utf8');
  }
  return Promise.resolve(fn(dir)).finally(() => {
    fs.rmSync(dir, { recursive: true, force: true });
  });
}

function makeFakeSpawn(onSpawn) {
  return (_cmd, args, opts) => {
    assert.deepEqual(opts.stdio, ['ignore', 'pipe', 'pipe']);
    const base = path.basename(args[0]);
    let timer = null;
    const child = Object.assign(new EventEmitter(), {
      stdout: new EventEmitter(),
      stderr: new EventEmitter(),
      killed: false,
      kill() {
        child.killed = true;
        if (timer) clearTimeout(timer);
        child.emit('close', null, 'SIGTERM');
      },
    });
    timer = onSpawn(base, child);
    return child;
  };
}

test('resolveTestConcurrency clamps to [1, 8] and defaults to 4', () => {
  assert.equal(DEFAULT_CONCURRENCY, 4);
  assert.equal(resolveTestConcurrency(undefined), 4);
  assert.equal(resolveTestConcurrency(''), 4);
  assert.equal(resolveTestConcurrency('abc'), 4);
  assert.equal(resolveTestConcurrency('0'), 4);
  assert.equal(resolveTestConcurrency('-3'), 4);
  assert.equal(resolveTestConcurrency('1'), 1);
  assert.equal(resolveTestConcurrency('4'), 4);
  assert.equal(resolveTestConcurrency('8'), 8);
  assert.equal(resolveTestConcurrency('9'), 8);
  assert.equal(resolveTestConcurrency('64'), 8);
});

test('discoverFrontendTests filters temp prefixes and excluded entries', () =>
  withTempTests(
    [
      'test_b.mjs',
      'test_a.js',
      'test_zz_skip.mjs',
      '_probe_skip.mjs',
      'temp_skip.js',
      'debug_skip.mjs',
      'scratch_skip.mjs',
      'helper.mjs',
    ],
    (dir) => {
      assert.equal(TEMP_TEST_PREFIX_RE.test('test_zz_skip.mjs'), true);
      assert.deepEqual(discoverFrontendTests(dir), ['test_a.js', 'test_b.mjs']);
      assert.deepEqual(
        discoverFrontendTests(dir, { excluded: { 'test_a.js': 'skip' } }),
        ['test_b.mjs'],
      );
      assert.deepEqual(
        discoverFrontendTests(dir, { excluded: new Set(['test_b.mjs']) }),
        ['test_a.js'],
      );
    },
  ));

test('runFrontendTestsParallel returns ok: false on empty directory', async () => {
  await withTempTests([], async (testsDir) => {
    const errors = [];
    const result = await runFrontendTestsParallel({
      testsDir,
      log: () => {},
      errorLog: (msg) => errors.push(msg),
    });
    assert.deepEqual(result, {
      ok: false,
      total: 0,
      passed: 0,
      failedFile: null,
      exitCode: 1,
    });
    assert.equal(errors.some((m) => m.includes('No test files discovered')), true);
  });
});

test('runFrontendTestsParallel enforces concurrency limit', async () => {
  await withTempTests(['test_1.mjs', 'test_2.mjs', 'test_3.mjs', 'test_4.mjs', 'test_5.mjs'], async (testsDir) => {
    let active = 0;
    let maxActive = 0;
    const logs = [];

    const result = await runFrontendTestsParallel({
      testsDir,
      concurrency: 2,
      log: (msg) => logs.push(msg),
      errorLog: () => {},
      spawnAsync: makeFakeSpawn((_base, child) => {
        active += 1;
        maxActive = Math.max(maxActive, active);
        return setTimeout(() => {
          active -= 1;
          child.emit('close', 0, null);
        }, 15);
      }),
    });

    assert.deepEqual(result, {
      ok: true,
      total: 5,
      passed: 5,
      failedFile: null,
      exitCode: 0,
    });
    assert.equal(maxActive, 2);
    assert.equal(logs.some((m) => m.includes('All 5 test files passed.')), true);
  });
});

test('runFrontendTestsParallel fail-fast kills active workers on failure', async () => {
  await withTempTests(['test_1.mjs', 'test_2.mjs', 'test_3.mjs'], async (testsDir) => {
    const spawned = [];
    const children = [];
    const stdoutWrites = [];
    const stderrWrites = [];
    const errors = [];

    const result = await runFrontendTestsParallel({
      testsDir,
      concurrency: 3,
      log: () => {},
      errorLog: (msg) => errors.push(msg),
      writeStdout: (text) => stdoutWrites.push(text),
      writeStderr: (text) => stderrWrites.push(text),
      spawnAsync: makeFakeSpawn((base, child) => {
        spawned.push(base);
        children.push(child);
        if (base === 'test_1.mjs') {
          return setTimeout(() => {
            child.stdout.emit('data', Buffer.from('fail stdout\n'));
            child.stderr.emit('data', Buffer.from('fail stderr\n'));
            child.emit('close', 2, null);
          }, 10);
        }
        return setTimeout(() => {
          child.emit('close', 0, null);
        }, 200);
      }),
    });

    assert.equal(result.ok, false);
    assert.equal(result.failedFile, 'test_1.mjs');
    assert.equal(result.exitCode, 2);
    assert.equal(spawned.length, 3);
    const killedCount = children.filter((c) => c.killed).length;
    assert.equal(killedCount, 2);
    assert.equal(stdoutWrites.join('').includes('fail stdout'), true);
    assert.equal(stderrWrites.join('').includes('fail stderr'), true);
    assert.equal(errors.some((m) => m.includes('FAILED') && m.includes('test_1.mjs')), true);
  });
});

test('runFrontendTestsParallel handles child error and signal termination', async () => {
  await withTempTests(['test_err.mjs'], async (testsDir) => {
    const errResult = await runFrontendTestsParallel({
      testsDir,
      concurrency: 1,
      log: () => {},
      errorLog: () => {},
      spawnAsync: makeFakeSpawn((_base, child) =>
        setTimeout(() => {
          child.emit('error', new Error('spawn ENOENT'));
        }, 5),
      ),
    });
    assert.deepEqual(errResult, {
      ok: false,
      total: 1,
      passed: 0,
      failedFile: 'test_err.mjs',
      exitCode: 1,
    });
  });

  await withTempTests(['test_sig.mjs'], async (testsDir) => {
    const sigResult = await runFrontendTestsParallel({
      testsDir,
      concurrency: 1,
      log: () => {},
      errorLog: () => {},
      spawnAsync: makeFakeSpawn((_base, child) =>
        setTimeout(() => {
          child.emit('close', null, 'SIGKILL');
        }, 5),
      ),
    });
    assert.deepEqual(sigResult, {
      ok: false,
      total: 1,
      passed: 0,
      failedFile: 'test_sig.mjs',
      exitCode: 1,
    });
  });
});

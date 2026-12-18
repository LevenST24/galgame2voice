import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { mkdtemp, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createPackServer } from '../frontend/dev/serve-pack.mjs';

function rawRequest(port, { method = 'GET', path = '/', headers = {} } = {}) {
  return new Promise((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port, method, path, headers }, res => {
      const chunks = [];
      res.on('data', chunk => chunks.push(chunk));
      res.on('end', () => {
        resolve({
          status: res.statusCode,
          headers: res.headers,
          body: Buffer.concat(chunks),
        });
      });
    });
    req.on('error', reject);
    req.end();
  });
}

async function withPackServer(fn) {
  const dir = await mkdtemp(join(tmpdir(), 'g2v-pack-sec-'));
  await writeFile(join(dir, 'expressions.json'), '{"ok":true}', 'utf8');
  await writeFile(join(dir, 'sprite.png'), Buffer.from([0x89, 0x50, 0x4e, 0x47]));
  await writeFile(join(dir, 'sprite.webp'), Buffer.from('RIFF\x00\x00\x00\x00WEBP'));

  const server = await createPackServer(dir);
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();

  try {
    await fn(port, dir);
  } finally {
    await new Promise(resolve => server.close(resolve));
    await rm(dir, { recursive: true, force: true });
  }
}

test('serve-pack: valid JSON, PNG, and WebP GET and HEAD requests', async () => {
  await withPackServer(async port => {
    const cases = [
      { path: '/expressions.json', type: 'application/json; charset=utf-8', body: '{"ok":true}' },
      { path: '/sprite.png', type: 'image/png' },
      { path: '/sprite.webp', type: 'image/webp' },
    ];

    for (const item of cases) {
      const getRes = await rawRequest(port, { method: 'GET', path: item.path });
      assert.equal(getRes.status, 200);
      assert.equal(getRes.headers['content-type'], item.type);
      assert.equal(getRes.headers['x-content-type-options'], 'nosniff');
      assert.equal(getRes.headers['cache-control'], 'no-cache');
      assert.equal(getRes.headers['vary'], 'Origin');
      if (item.body) assert.equal(getRes.body.toString('utf8'), item.body);

      const headRes = await rawRequest(port, { method: 'HEAD', path: item.path });
      assert.equal(headRes.status, 200);
      assert.equal(headRes.headers['content-type'], item.type);
      assert.equal(headRes.body.length, 0);
    }
  });
});

test('serve-pack: blocks path traversal, backslash, colon, and null-byte with 403', async () => {
  await withPackServer(async port => {
    const blockedPaths = [
      '/../secret.json',
      '/sub/../../secret.json',
      '/%2e%2e/secret.json',
      '/sub/%2e%2e/%2e%2e/secret.json',
      '/sub\\secret.json',
      '/C:/secret.json',
      '/expressions.json%00.png',
    ];

    for (const path of blockedPaths) {
      const res = await rawRequest(port, { method: 'GET', path });
      assert.equal(res.status, 403, `Expected 403 for ${path}, got ${res.status}`);
    }
  });
});

test('serve-pack: returns 400 on invalid percent-encoding', async () => {
  await withPackServer(async port => {
    const res = await rawRequest(port, { method: 'GET', path: '/%ZZ' });
    assert.equal(res.status, 400);
  });
});

test('serve-pack: rejects non-GET/HEAD methods with 405 and Allow header', async () => {
  await withPackServer(async port => {
    for (const method of ['POST', 'DELETE']) {
      const res = await rawRequest(port, { method, path: '/expressions.json' });
      assert.equal(res.status, 405);
      assert.equal(res.headers['allow'], 'GET, HEAD');
    }
  });
});

test('serve-pack: enforces loopback Origin allowlist', async () => {
  await withPackServer(async port => {
    const evil = await rawRequest(port, {
      method: 'GET',
      path: '/expressions.json',
      headers: { Origin: 'https://evil.example' },
    });
    assert.equal(evil.status, 403);

    for (const origin of ['http://127.0.0.1:3015', 'http://localhost:5173']) {
      const ok = await rawRequest(port, {
        method: 'GET',
        path: '/expressions.json',
        headers: { Origin: origin },
      });
      assert.equal(ok.status, 200);
      assert.equal(ok.headers['access-control-allow-origin'], origin);
      assert.equal(ok.headers['x-content-type-options'], 'nosniff');
    }
  });
});

// The backup file name uses the player's local date, not UTC.
process.env.TZ = 'Asia/Shanghai';
import assert from 'node:assert/strict';

globalThis.document = { getElementById: () => null };
const { backupFileStamp } = await import('../frontend/src/controllers/session_backup.js');

// 2026-12-01 07:05:09 in Shanghai is still 2026-11-30 in UTC.
assert.equal(backupFileStamp(new Date('2026-11-30T23:05:09Z')), '2026-12-01T07-05-09');
assert.match(backupFileStamp(), /^\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}$/);
console.log('session backup file name: 2 passed');

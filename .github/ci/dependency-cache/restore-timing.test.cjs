'use strict';
const assert = require('node:assert/strict');
const {createHash} = require('node:crypto');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const {startTiming, preserveRestoreTiming} = require('./restore-timing.cjs');
const prefix = 'Dependency cache restore timing ';

test('slow queue and restore stages correlate without exposing the cache key or signed URL', t => {
  const before = process.env.GITHUB_ACTIONS;
  process.env.GITHUB_ACTIONS = 'true';
  t.after(() => {
    if (before === undefined) delete process.env.GITHUB_ACTIONS;
    else process.env.GITHUB_ACTIONS = before;
  });
  const lines = [];
  t.mock.method(console, 'info', line => lines.push(line));
  let now = 1796396400000;
  t.mock.method(Date, 'now', () => now);
  const key = 'https://private-key-canary.invalid/?sig=signature-canary';
  const queued = startTiming(key, 'queue');
  now += 12000;
  queued('success');
  const restore = startTiming(key, 'restore');
  const archive = startTiming(key, 'archive', 1);
  now += 1000;
  archive('failure');
  now += 10000;
  restore('success');
  startTiming(key, 'metadata', 1)('success'); // Ordinary fast reads stay quiet.
  assert.equal(lines.length, 3);
  const rows = lines.map(line => JSON.parse(line.slice(prefix.length)));
  assert.deepEqual(rows.map(row => [row.phase, row.elapsedMs, row.outcome]),
    [['queue', 12000, 'success'], ['archive', 1000, 'failure'], ['restore', 11000, 'success']]);
  assert(rows.every(row => row.objectId === createHash('sha256').update(key).digest('hex')));
  assert.equal(rows[1].attempt, 1);
  assert(!lines.join('\n').match(/private-key-canary|signature-canary/));
});

test('artifact parser retains bounded timings and removes arbitrary fields before export', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'cache-restore-timing-'));
  t.after(() => fs.rm(dir, {recursive: true, force: true}));
  t.mock.method(console, 'info', () => {});
  const row = {objectId: 'a'.repeat(64), phase: 'archive', attempt: 2,
    startedAt: '2026-12-04T15:00:00.000Z', elapsedMs: 12000, outcome: 'success'};
  const log = [
    prefix + 'invalid json',
    prefix + JSON.stringify({...row, phase: 'secret-canary'}),
    prefix + JSON.stringify({...row, attempt: 99}),
    prefix + JSON.stringify({...row, elapsedMs: -1}),
    prefix + JSON.stringify({...row, url: 'https://secret-canary/?sig=secret-canary',
      authorization: 'Bearer secret-canary', error: 'secret-canary'}),
  ].join('\n');
  const file = await preserveRestoreTiming(dir, log);
  assert.deepEqual(JSON.parse(await fs.readFile(file, 'utf8')), {version: 1, records: [row]});
  assert.equal((await fs.stat(file)).mode & 0o777, 0o600);
  assert.equal(await preserveRestoreTiming(dir, 'no timing records'), null);
});

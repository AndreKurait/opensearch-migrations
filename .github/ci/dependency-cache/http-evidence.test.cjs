'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const {readHttpEvidence} = require('./http-evidence.cjs');
const {safeRestore} = require('./github-restore.cjs');
const {finish} = require('../../actions/dependency-cache/finish.cjs');
const prefix = 'Dependency cache HTTP evidence ';

test('post-export parser retains only bounded diagnostic fields', () => {
  const base = {objectId: 'a'.repeat(64), attempt: 1, status: 503,
    startedAt: '2026-12-03T17:00:00.000Z', elapsedMs: 123};
  const log = ['not a record', prefix + 'invalid json', prefix + JSON.stringify(null),
    prefix + JSON.stringify({...base, objectId: 'secret-canary'}),
    prefix + JSON.stringify({...base, url: 'https://secret-canary.invalid/?sig=secret-canary',
      serviceErrorCode: 'https://secret-canary.invalid', serviceRequestId: 'secret-canary',
      retryAfterSeconds: 'secret-canary', authorization: 'Bearer secret-canary'}),
    prefix + JSON.stringify({...base, serviceErrorCode: 'ServerBusy',
      serviceRequestId: '12345678-abcd', retryAfterSeconds: '2'})].join('\n');
  const records = readHttpEvidence(log);
  assert.equal(records.length, 2);
  assert.deepEqual(records[0], base);
  assert.equal(records[1].serviceErrorCode, 'ServerBusy');
  assert(!JSON.stringify(records).includes('secret-canary'));
});

test('real HTTP failure records survive the real post-action artifact upload and cleanup', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'cache-http-post-'));
  t.after(() => fs.rm(dir, {recursive: true, force: true}));
  const lines = [];
  t.mock.method(console, 'info', line => lines.push(line));
  t.mock.method(console, 'warn', line => lines.push(line));
  t.mock.method(process, 'kill', () => { throw Object.assign(new Error('gone'), {code: 'ESRCH'}); });
  const originalExitCode = process.exitCode;
  const values = {STATE_service_dir: dir, STATE_service_pid: '4242', GITHUB_ACTIONS: 'true',
    GITHUB_REF: 'refs/heads/ci/diagnose-cache-http-export', GITHUB_EVENT_NAME: 'workflow_dispatch',
    INPUT_MODE: 'read', CI_DEPENDENCY_STRICT_READ: '1', GITHUB_STEP_SUMMARY: undefined};
  const before = Object.fromEntries(Object.keys(values).map(key => [key, process.env[key]]));
  const set = data => { for (const [key, value] of Object.entries(data)) {
    if (value === undefined) delete process.env[key]; else process.env[key] = value;
  }};
  set(values);
  t.after(() => { set(before); process.exitCode = originalExitCode; });
  const key = 'private-key-canary';
  await assert.rejects(safeRestore(['cache/blob'], key, [], {
    destination: path.join(dir, 'payload'), delay: async () => {},
    download: async () => ({ok: true, matchedKey: key,
      signedDownloadUrl: 'https://productionresultssa9.blob.core.windows.net/blob?sig=signature-canary'}),
    request: async () => new Response('body-canary', {status: 503, headers: {
      'x-ms-error-code': 'ServerBusy', 'x-ms-request-id': '12345678-abcd',
      'authorization': 'Bearer token-canary',
    }}),
  }), /HTTP_503/);
  await fs.writeFile(path.join(dir, 'done'), '');
  await fs.writeFile(path.join(dir, 'origin-requests.jsonl'), '');
  await fs.writeFile(path.join(dir, 'service.log'), lines.join('\n'));
  let uploaded;
  let uploadedTiming;
  await finish({uploadArtifact: async (name, files, root) => {
    assert(name.startsWith('dependency-report-'));
    assert.equal(root, dir);
    const file = files.find(file => path.basename(file) === 'cache-http-evidence.json');
    assert(file, 'HTTP evidence must be included before service.log is removed');
    uploaded = JSON.parse(await fs.readFile(file, 'utf8'));
    const timing = files.find(file => path.basename(file) === 'cache-restore-timing.json');
    assert(timing, 'Restore timings must survive service directory cleanup');
    uploadedTiming = JSON.parse(await fs.readFile(timing, 'utf8'));
  }});
  assert.equal(uploaded.failures.length, 5);
  assert.deepEqual(uploaded.failures.map(row => row.attempt), [1, 2, 3, 4, 5]);
  assert(uploaded.failures.every(row => row.serviceErrorCode === 'ServerBusy'));
  assert.equal(uploadedTiming.records.length, 5);
  assert(uploadedTiming.records.every(row => row.phase === 'archive' && row.outcome === 'failure'));
  assert(!JSON.stringify(uploadedTiming).match(/private-key-canary|signature-canary|body-canary|token-canary/));
  assert(!JSON.stringify(uploaded).match(/private-key-canary|signature-canary|body-canary|token-canary/));
  assert(lines.some(line => line.includes('Cache archive at productionresultssa9.blob.core.windows.net failed')));
  assert.equal(process.exitCode, originalExitCode);
  await assert.rejects(fs.stat(dir), {code: 'ENOENT'});
});

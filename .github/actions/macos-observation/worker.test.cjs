'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const {processes, runtimeHosts, runnerServiceHosts, trustedLoopback, safeCode} = require('./worker.cjs');
const {timingRecords} = require('../../ci/dependency-cache/cache-timing.cjs');

test('process observations retain only numeric metrics and approved executable basenames', () => {
  const rows = processes([
    '101 1 501 2048 1.5 /private/secret-canary/bin/node',
    '102 1 600 4096 80.0 /tmp/jdk/bin/java',
    '103 1 501 1024 0.0 /tmp/secret-canary',
    '104 1 501 1024 0.0 node --token=secret-canary',
    '105 1 501 1024 0.0 /runner/bin/Runner.Worker',
  ].join('\n'));
  assert.deepEqual(rows.map(row => row.name), ['java', 'node', 'Runner.Worker']);
  assert(!JSON.stringify(rows).includes('secret-canary'));
  assert(rows.every(row => Number.isFinite(row.rssKiB) && Number.isFinite(row.cpuPercent)));
});

test('runtime observations discard paths, signatures and tokens and reject alternate destinations', () => {
  const rows = runtimeHosts({
    ACTIONS_RUNTIME_URL: 'https://pipelines.actions.githubusercontent.com/private?sig=secret-canary',
    ACTIONS_CACHE_URL: 'https://cache.actions.githubusercontent.com/',
    ACTIONS_RESULTS_URL: 'https://results.githubapp.com/',
    ACTIONS_RUNTIME_TOKEN: 'secret-canary',
  });
  assert.equal(rows.length, 3);
  assert(!JSON.stringify(rows).includes('secret-canary'));
  for (const url of [
    'http://pipelines.actions.githubusercontent.com/',
    'https://pipelines.actions.githubusercontent.com.attacker.example/',
    'https://user:password@pipelines.actions.githubusercontent.com/',
    'https://pipelines.actions.githubusercontent.com:8443/',
    'https://127.0.0.1/',
  ]) assert.throws(() => runtimeHosts({ACTIONS_RUNTIME_URL: url}), /Invalid observation/);
  assert.equal(safeCode({code: 'secret-canary'}), 'OBSERVATION_FAILED');
  assert.equal(safeCode({code: 'ETIMEDOUT'}), 'ETIMEDOUT');
});

test('cache timing observations reconstruct only the approved schema', () => {
  const row = {at: '2026-12-03T14:00:00.000Z', event: 'archive-start',
    id: 'a'.repeat(64), attempt: 2, signature: 'secret-canary'};
  const records = timingRecords('Dependency cache timing ' + JSON.stringify(row));
  assert.equal(records.length, 1);
  assert(!JSON.stringify(records).includes('secret-canary'));
  assert.deepEqual(Object.keys(records[0]), ['at', 'event', 'id', 'attempt']);
});

test('trusted loopback probe completes and closes its sockets', async () => {
  assert.deepEqual(await trustedLoopback(), {connected: true});
});

test('runner settings reuse the actual guard parser without exposing configuration secrets', async t => {
  const temp = await fs.mkdtemp(path.join(os.tmpdir(), 'runner-settings-proof-'));
  t.after(() => fs.rm(temp, {recursive: true, force: true}));
  const workspace = path.join(temp, 'work/repo/repo');
  const settings = path.join(temp, 'work/actions-runner');
  await fs.mkdir(workspace, {recursive: true});
  await fs.mkdir(path.join(settings, 'cached'), {recursive: true});
  await fs.writeFile(path.join(settings, '.runner'), JSON.stringify({
    ServerUrlV2: 'https://user:secret-canary@broker.actions.githubusercontent.com/private?sig=secret-canary',
    token: 'secret-canary',
  }));
  await fs.writeFile(path.join(settings, 'cached/.runner_migrated'), JSON.stringify({
    ServerUrl: 'https://service.actions.githubusercontent.com.attacker.example/secret-canary',
    ServerUrlV2: 'https://pipelines.actions.githubusercontent.com/secret-canary',
  }));
  const previous = process.env.RUNNER_WORKSPACE;
  process.env.RUNNER_WORKSPACE = workspace;
  t.after(() => {
    if (previous === undefined) delete process.env.RUNNER_WORKSPACE;
    else process.env.RUNNER_WORKSPACE = previous;
  });
  const result = await runnerServiceHosts();
  assert.equal(result.available, true);
  assert(result.hosts.includes('broker.actions.githubusercontent.com'));
  assert(result.hosts.includes('pipelines.actions.githubusercontent.com'));
  assert(!JSON.stringify(result).match(/secret-canary|attacker|private|sig=|user:/));
});

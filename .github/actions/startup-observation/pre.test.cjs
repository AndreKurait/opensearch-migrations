'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, 'pre.cjs'), 'utf8');

async function execute(overrides = {}) {
  let spawned = 0;
  const errors = [];
  const process = {platform: 'linux', env: {RUNNER_ENVIRONMENT: 'github-hosted',
    GITHUB_REPOSITORY: 'AndreKurait/opensearch-migrations',
    GITHUB_REF: 'refs/heads/ci/diagnose-linux22-fixed-agent', GITHUB_EVENT_NAME: 'workflow_dispatch',
    GITHUB_RUN_ID: '123', GITHUB_RUN_ATTEMPT: '1', GITHUB_SHA: 'a'.repeat(40), ...overrides}};
  const dependencies = {
    'node:fs/promises': {mkdtemp: async () => '/tmp/startup-observation-test',
      chmod: async () => {}, writeFile: async () => {}, appendFile: async () => {},
      open: async () => ({fd: 3, close: async () => {}}), access: async () => {}},
    'node:os': {tmpdir: () => '/tmp'}, 'node:path': path,
    'node:child_process': {spawn: () => { spawned++; return {pid: 123, unref() {}}; }},
    'node:timers/promises': {setTimeout: async () => {}},
  };
  vm.runInNewContext(source, {process, __dirname, Set, console: {error: message => errors.push(message)},
    require: name => { assert(Object.hasOwn(dependencies, name)); return dependencies[name]; }});
  await new Promise(setImmediate);
  return {spawned, errors, exitCode: process.exitCode};
}

test('paired diagnostic branch reaches observer initialization', async () => {
  const result = await execute();
  assert.equal(result.spawned, 1);
  assert.deepEqual(result.errors, []);
  assert.equal(result.exitCode, undefined);
});

for (const override of [{GITHUB_REF: 'refs/heads/ci/diagnose-linux-startup-loss'},
  {GITHUB_REF: 'refs/heads/main'}, {GITHUB_EVENT_NAME: 'pull_request'},
  {GITHUB_REPOSITORY: 'other/repository'}, {RUNNER_ENVIRONMENT: 'self-hosted'}]) {
  test(`untrusted observer context is rejected: ${JSON.stringify(override)}`, async () => {
    const result = await execute(override);
    assert.equal(result.spawned, 0);
    assert.equal(result.exitCode, 1);
    assert.deepEqual(result.errors, ['Requires the dedicated trusted startup diagnostic']);
  });
}

'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const util = require('node:util');
const script = fs.readFileSync(path.join(__dirname, 'runtime_dns.js'), 'utf8');

async function execute(overrides = {}, dnsFails = false) {
  const calls = [];
  let report, destination, mode, error;
  const child = function() {};
  child[util.promisify.custom] = async (file, args, options) => {
    calls.push({file, args, options});
    if (dnsFails) throw new Error('secret-canary');
    return {stdout: '["13.107.42.16"]'};
  };
  const env = {
    RUNNER_TEMP: '/tmp/runtime-dns-test',
    ACTIONS_RUNTIME_URL: 'https://pipelines.actions.githubusercontent.com/private?sig=secret-canary',
    ACTIONS_CACHE_URL: 'https://cache.actions.githubusercontent.com/',
    ACTIONS_RESULTS_URL: 'https://results.githubapp.com/',
    ACTIONS_RUNTIME_TOKEN: 'secret-canary',
    ...overrides,
  };
  const modules = name => {
    if (name === 'node:child_process') return {execFile: child};
    if (name === 'node:fs/promises') return {
      writeFile: async (file, text, options) => {
        destination = file; report = JSON.parse(text); mode = options.mode;
      },
    };
    return require(name);
  };
  try {
    await vm.runInNewContext('(async () => {\n' + script + '\n})()', {
      process: {env}, require: modules, URL, core: {info() {}},
    });
  } catch (caught) { error = caught; }
  return {calls, report, destination, mode, error: error?.message};
}

test('only runtime hostnames reach isolated bounded DNS children and the private report', async () => {
  const result = await execute();
  assert.equal(result.error, undefined);
  assert.equal(result.calls.length, 4);
  assert.equal(result.mode, 0o600);
  assert.equal(result.destination, '/tmp/runtime-dns-test/runtime-dns-metadata.json');
  assert.equal(result.report.sources.ACTIONS_RUNTIME_URL, 'pipelines.actions.githubusercontent.com');
  for (const call of result.calls) {
    assert.equal(call.file, '/usr/bin/python3');
    assert.equal(call.args[0], '-I');
    assert.equal(call.options.timeout, 8000);
    assert.equal(call.options.killSignal, 'SIGKILL');
    assert.equal(JSON.stringify(call.options.env), JSON.stringify({PATH: '/usr/bin:/bin'}));
  }
  assert(!JSON.stringify(result).includes('secret-canary'));
});

test('alternate origins, credentials, ports and HTTP are rejected before any lookup', async () => {
  for (const url of [
    'https://pipelines.actions.githubusercontent.com.attacker.example/',
    'https://user:secret-canary@pipelines.actions.githubusercontent.com/',
    'https://pipelines.actions.githubusercontent.com:8443/',
    'http://pipelines.actions.githubusercontent.com/',
    'https://127.0.0.1/',
  ]) {
    const result = await execute({ACTIONS_RUNTIME_URL: url});
    assert.match(result.error, /Unrecognized action runtime service hostname/);
    assert.equal(result.calls.length, 0);
    assert(!JSON.stringify(result).includes('secret-canary'));
  }
});

test('lookup failures retain an explicit safe class and fail the refresh', async () => {
  const result = await execute({}, true);
  assert.match(result.error, /Runtime DNS refresh incomplete/);
  assert(result.report.results.every(row => row.error === 'DNS_LOOKUP_FAILED'));
  assert(!JSON.stringify(result).includes('secret-canary'));
});

test('missing action runtime metadata cannot be reported as a complete refresh', async () => {
  const result = await execute({ACTIONS_RUNTIME_URL: ''});
  assert.match(result.error, /Runtime DNS refresh incomplete/);
});

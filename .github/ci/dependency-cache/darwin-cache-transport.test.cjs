'use strict';

const assert = require('node:assert/strict');
const {EventEmitter} = require('node:events');
const {PassThrough} = require('node:stream');
const {promisify} = require('node:util');
const test = require('node:test');
const childProcess = require('node:child_process');
const https = require('node:https');

test('macOS cache responses preserve Retry-After for the archive backoff policy', async t => {
  const original = childProcess.execFile;
  const authorize = () => assert.fail('Use the promisified route helper');
  authorize[promisify.custom] = async () => ({stdout: '192.0.2.1\n'});
  childProcess.execFile = authorize;
  t.after(() => { childProcess.execFile = original; });
  t.mock.method(https, 'request', (url, options) => {
    assert.equal(url.hostname, 'cache.example.invalid');
    assert.equal(options.servername, url.hostname);
    const request = new EventEmitter();
    request.end = () => {
      const response = new PassThrough();
      response.statusCode = 503;
      response.headers = {'retry-after': '120', 'content-type': 'text/plain'};
      request.emit('response', response);
      response.end('temporarily unavailable');
    };
    return request;
  });
  const {requestGitHub} = require('./darwin-cache-transport.cjs');
  const response = await requestGitHub(new URL('https://cache.example.invalid/archive'), 'archive');
  assert.equal(response.status, 503);
  assert.equal(response.headers.get('retry-after'), '120');
  assert.equal(await response.text(), 'temporarily unavailable');
});

test('cache DNS completes asynchronously so an unreachable address can retry safely', async t => {
  const original = childProcess.execFile;
  const authorize = () => assert.fail('Use the promisified route helper');
  authorize[promisify.custom] = async () => ({stdout: '2001:db8::1\n192.0.2.1\n'});
  childProcess.execFile = authorize;
  const modulePath = require.resolve('./darwin-cache-transport.cjs');
  delete require.cache[modulePath];
  t.after(() => {
    childProcess.execFile = original;
    delete require.cache[modulePath];
  });
  let attempts = 0;
  t.mock.method(https, 'request', (url, options) => {
    const request = new EventEmitter();
    request.end = () => {};
    let constructing = true;
    options.lookup(url.hostname, {}, (error, address, family) => {
      assert.equal(constructing, false, 'lookup must not fail inside the TLS constructor');
      assert.ifError(error);
      assert.equal(options.servername, url.hostname);
      if (++attempts === 1) {
        assert.equal(address, '2001:db8::1');
        assert.equal(family, 6);
        request.emit('error', Object.assign(new Error('No IPv6 route'), {code: 'ENETUNREACH'}));
      } else {
        assert.equal(address, '192.0.2.1');
        assert.equal(family, 4);
        const response = new PassThrough();
        response.statusCode = 200;
        response.headers = {'content-type': 'application/octet-stream'};
        request.emit('response', response);
        response.end('verified fixture');
      }
    });
    constructing = false;
    return request;
  });
  const {requestGitHub} = require('./darwin-cache-transport.cjs');
  const response = await requestGitHub(new URL('https://cache.example.invalid/archive'), 'archive');
  assert.equal(await response.text(), 'verified fixture');
  assert.equal(attempts, 2);
});

for (const [exitCode, expected] of [[71, 'CACHE_DNS_FAILED'], [72, 'CACHE_ROUTE_FAILED'],
  [73, 'CACHE_ROUTE_POLICY_REJECTED'], [74, 'CACHE_HELPER_OS_FAILED'], [75, 'EAI_AGAIN'], [1, 'CACHE_HELPER_EXIT_1'],
  ['ETIMEDOUT', 'ETIMEDOUT'], [undefined, 'CACHE_HELPER_FAILED']]) {
  test(`route helper failure ${exitCode} retains only its safe class`, async t => {
    const original = childProcess.execFile;
    const authorize = () => assert.fail('Use the promisified route helper');
    authorize[promisify.custom] = async () => {
      throw Object.assign(new Error('secret-canary'), {code: exitCode,
        stderr: 'Bearer secret-canary', stdout: 'https://secret-canary.invalid/?sig=secret-canary'});
    };
    childProcess.execFile = authorize;
    const modulePath = require.resolve('./darwin-cache-transport.cjs');
    delete require.cache[modulePath];
    t.after(() => { childProcess.execFile = original; delete require.cache[modulePath]; });
    t.mock.method(https, 'request', () => assert.fail('No TLS request after authorization fails'));
    const {requestGitHub} = require(modulePath);
    await assert.rejects(requestGitHub(new URL('https://cache.example.invalid/archive'), 'archive'), error => {
      assert.equal(error.code, expected);
      assert(!String(error).includes('secret-canary'));
      assert(!JSON.stringify(error).includes('secret-canary'));
      return true;
    });
  });
}

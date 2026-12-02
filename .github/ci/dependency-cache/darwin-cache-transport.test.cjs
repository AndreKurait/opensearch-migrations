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

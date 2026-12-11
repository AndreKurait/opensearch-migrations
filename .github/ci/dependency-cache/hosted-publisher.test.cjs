'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {fetchForSync} = require('./hosted-publisher.cjs');

test('publication defers unavailable origins and propagates verification errors', async () => {
  const key = '/maven/example/module/1/module-1.jar';
  for (const failure of [new TypeError('fetch failed', {cause: {code: 'ECONNRESET'}}),
    Object.assign(new Error('origin unavailable'), {status: 503})]) {
    assert.equal(await fetchForSync(key, 'unused', async () => {throw failure;}), undefined);
  }
  await assert.rejects(fetchForSync(key, 'unused', async () => {throw new Error('digest mismatch');}), /digest mismatch/);
});

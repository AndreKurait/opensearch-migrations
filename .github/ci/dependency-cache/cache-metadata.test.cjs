'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {listMainCaches} = require('./cache-metadata.cjs');

test('base inventory retries gateway failures without losing branch filtering', async () => {
  const main = {ref: 'refs/heads/main', key: 'example-main'};
  const responses = [new Response('', {status: 504}), Response.json({actions_caches: [main, {ref: 'refs/heads/other'}]})];
  const rows = await listMainCaches({repository: 'owner/repo', prefix: 'example-', request: async () => responses.shift(), delay: async () => {}});
  assert.deepEqual(rows, [main]);
  assert.equal(responses.length, 0);
});

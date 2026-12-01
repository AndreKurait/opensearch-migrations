'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {serviceImages} = require('./bootstrap.cjs');

test('hosted strict replay cannot bootstrap images outside the protected cache', async t => {
  const names = ['GITHUB_ACTIONS', 'CI_DEPENDENCY_STRICT_READ', 'CI_SERVICE_IMAGE_CACHE_KEY'];
  const before = Object.fromEntries(names.map(name => [name, process.env[name]]));
  t.after(() => {
    for (const name of names)
      if (before[name] === undefined) delete process.env[name];
      else process.env[name] = before[name];
  });
  process.env.GITHUB_ACTIONS = 'true';
  process.env.CI_DEPENDENCY_STRICT_READ = '1';
  delete process.env.CI_SERVICE_IMAGE_CACHE_KEY;
  await assert.rejects(serviceImages('read'), {code: 'SERVICE_IMAGE_CACHE_REQUIRED'});
  // Local integration fixtures can still supply their own already-pinned image IDs.
  delete process.env.GITHUB_ACTIONS;
  assert.equal(await serviceImages('read'), undefined);
});

'use strict';

const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const {serve} = require('./cli.cjs');
for (const bodyFails of [false, true]) {
  test(`shutdown drains transport reads before deleting reader files (body fails: ${bodyFails})`, {timeout: 10000}, async t => {
    for (const name of ['GITHUB_ACTIONS', 'CODEBUILD_BUILD_ID', 'CI_GRADLE_REMOTE_CACHE', 'CI_CACHE_TRUSTED_DOCKER']) {
      const value = process.env[name];
      delete process.env[name];
      t.after(() => {
        if (value === undefined) delete process.env[name];
        else process.env[name] = value;
      });
    }
    const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'dependency-shutdown-'));
    t.after(() => fs.rm(dir, {recursive: true, force: true}));
    const previous = process.cwd();
    process.chdir(dir);
    t.after(() => process.chdir(previous));
    const bytes = Buffer.from('verified cache payload still needed by the transport');
    const file = path.join(dir, 'reader-blob');
    await fs.writeFile(file, bytes);
    let entered, release;
    const reading = new Promise(resolve => { entered = resolve; });
    const drain = new Promise(resolve => { release = resolve; });
    let request, response, closing;
    const order = [];
    const packages = {
      handle: async () => false,
      close() {
        return closing ??= (async () => {
          release();
          if (request) response = await request;
          order.push('transport');
        })();
      },
    };
    t.after(() => packages.close());
    const store = {
      entries: [], resolve: async () => undefined,
      async close() {
        order.push('reader');
        await fs.rm(file, {force: true});
      },
    };
    const failure = new Error('test body failed');
    const run = serve(store, 'read', async () => {
      request = (async () => {
        entered();
        await drain;
        return fs.readFile(file);
      })();
      await reading;
      if (bodyFails) throw failure;
    }, packages);
    if (bodyFails) await assert.rejects(run, error => error === failure);
    else await run;
    // The service's outer cleanup also closes the transport after serve returns.
    await packages.close();
    assert.deepEqual(response, bytes);
    assert.deepEqual(order, ['transport', 'reader']);
    await assert.rejects(fs.stat(file), {code: 'ENOENT'});
  });
}

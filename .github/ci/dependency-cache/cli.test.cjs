'use strict';

const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const {createHash} = require('node:crypto');
const {serve} = require('./cli.cjs');
const {startAdapter} = require('./openartifact/adapter.cjs');
const {jobSigner} = require('./openartifact/adapter-auth.cjs');
const {blobKey} = require('./openartifact/storage.cjs');

for (const bodyFails of [false, true]) {
  test(`shutdown drains adapter reads before deleting reader files (body fails: ${bodyFails})`, {timeout: 10000}, async t => {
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
    const bytes = Buffer.from('verified cache payload still needed by the adapter');
    const digest = createHash('sha256').update(bytes).digest('hex');
    const file = path.join(dir, 'reader-blob');
    await fs.writeFile(file, bytes);
    const entry = {key: '/maven/example.jar', digest, size: bytes.length, type: 'application/java-archive'};
    let entered, release;
    const reading = new Promise(resolve => { entered = resolve; });
    const drain = new Promise(resolve => { release = resolve; });
    const adapter = await startAdapter({
      entries: [entry], tempDirectory: dir,
      async resolve() {
        entered();
        await drain;
        return {...entry, path: file};
      },
    });
    let request, response, closing;
    const order = [];
    const packages = {
      handle: async () => false,
      close() {
        return closing ??= (async () => {
          release();
          if (request) response = await request;
          await adapter.close();
          order.push('adapter');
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
      const url = new URL(`${adapter.url}/${adapter.bucket}/${blobKey(digest)}`);
      const signed = await jobSigner(adapter.credentials, adapter.region).sign({
        hostname: url.hostname, path: url.pathname, protocol: url.protocol,
        method: 'GET', headers: {host: url.host},
      });
      request = fetch(url, {headers: signed.headers}).then(async res => ({
        status: res.status, body: Buffer.from(await res.arrayBuffer()),
      }));
      await reading;
      if (bodyFails) throw failure;
    }, packages);
    if (bodyFails) await assert.rejects(run, error => error === failure);
    else await run;
    // The service's outer cleanup also closes the transport after serve returns.
    await packages.close();
    assert.equal(response.status, 200);
    assert.deepEqual(response.body, bytes);
    assert.deepEqual(adapter.metrics.errors, {});
    assert.deepEqual(order, ['adapter', 'reader']);
    await assert.rejects(fs.stat(file), {code: 'ENOENT'});
  });
}

'use strict';
const assert = require('node:assert/strict');
const {createHash} = require('node:crypto');
const {mkdtemp, writeFile, rm} = require('node:fs/promises');
const {tmpdir} = require('node:os');
const path = require('node:path');
const images = require('./images.json');
const {startStack} = require('./stack.cjs');

async function verify() {
  const dir = await mkdtemp(path.join(tmpdir(), 'gradle-raw-check-'));
  const file = path.join(dir, 'output');
  const body = Buffer.from('Gradle output transport check');
  const digest = createHash('sha256').update(body).digest('hex');
  const key = digest.slice(0, 32);
  const publish = process.env.CI_NATIVE_CHECK_PHASE === 'publish';
  let stack;
  try {
    await writeFile(file, body);
    const imageIds = Object.fromEntries(Object.entries(images).map(([name, image]) => [name, image[process.env.RUNNER_ARCH]]));
    // A fresh reader imports only the package path and digest. Its volume starts empty.
    const resource = 'org/example/native-cache-check/1/check.jar';
    const snapshot = publish ? [] : [{repo: 'maven-central', key: resource, size: body.length,
      digest, type: 'application/octet-stream', status: 200, accessed: Date.now()}];
    stack = await startStack({imageIds, mode: 'read', storage: {type: 'github-actions', publish}, snapshot});
    if (publish) await stack.putGradleOutput(key, {file, digest});
    const response = publish ? await stack.getGradleOutput(key, 'GET') : await fetch(`${stack.url}/repos/maven-all/${resource}`);
    assert.equal(response.status, 200);
    if (publish) assert.equal(response.headers.get('x-checksum-sha256'), digest);
    assert.deepEqual(Buffer.from(await response.arrayBuffer()), body);
    console.log('OpenArtifact served verified Gradle output on the isolated runner.');
  } finally {
    try { await stack?.close(); } finally {
      await rm(dir, {recursive: true, force: true});
    }
  }
}
module.exports = {verify};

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
    const gradleOutputs = publish ? [] : [{key, digest, bytes: body.length}];
    stack = await startStack({imageIds, mode: 'read', storage: {type: 'github-actions', publish}, gradleOutputs});
    if (publish) await stack.putGradleOutput(key, {file, digest});
    const response = await stack.getGradleOutput(key, 'GET');
    assert.equal(response.status, 200);
    assert.equal(response.headers.get('x-checksum-sha256'), digest);
    assert.deepEqual(Buffer.from(await response.arrayBuffer()), body);
    console.log('OpenArtifact served verified Gradle output on the isolated runner.');
  } finally {
    try { await stack?.close(); } finally {
      await rm(dir, {recursive: true, force: true});
    }
  }
}
module.exports = {verify};

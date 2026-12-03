'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const {createHash} = require('node:crypto');
const {execFile} = require('node:child_process');
const {promisify} = require('node:util');
const {openReader} = require('./github-store.cjs');
const {openReadStore} = require('./openartifact/cold.cjs');
const {pinnedRawDigest} = require('./proxy.cjs');
const run = promisify(execFile);
const keys = [
  '/benchmark/corpora/geonames/documents-2-1k.json.bz2',
  '/benchmark/corpora/nested/documents-1k.json.bz2',
  '/benchmark/corpora/nyc_taxis/documents-1k.json.bz2',
  ...['18', '19', '20', '21', '22', '23', '24'].map(day =>
    `/benchmark/corpora/http_logs/documents-${day}1998-1k.json.bz2`),
  '/benchmark/workloads/fc64258a9b2ed2451423d7758ca1c5880626c520.tar.gz',
];
(async () => {
  const output = process.env.CACHE_PROOF_OUTPUT;
  assert.ok(output && path.isAbsolute(output));
  const result = {version: 1, run: process.env.GITHUB_RUN_ID, head: process.env.GITHUB_SHA,
    fixtures: [], coldAttempts: 0, simulatedVerifiedAt: 0, success: false,
    scope: 'Real published payloads through a deliberately aged normal-reader catalog view. Not full CI or zero-cache-error proof.'};
  let reader, store, activeKey;
  try {
    reader = await openReader();
    const wanted = new Set(keys);
    // Only the exposed timestamps are aged; the reader's verified metadata and payloads stay unchanged.
    const view = {...reader, entries: reader.entries.map(entry => wanted.has(entry.key) ? {...entry, verifiedAt: 0} : entry)};
    store = await openReadStore({openReader: async () => view,
      cold: {resolve: async key => {result.coldAttempts++; throw new Error(`Unexpected origin attempt for ${key}`);}},
      reportMiss: key => {throw new Error(`Published fixture missing: ${key}`);}});
    for (const key of keys) {
      activeKey = key;
      const item = await store.resolve(key);
      assert.ok(item);
      const bytes = await fs.readFile(item.path);
      const digest = createHash('sha256').update(bytes).digest('hex');
      assert.equal(digest, pinnedRawDigest(key));
      assert.equal(bytes.length, item.size);
      const row = {key, digest, size: bytes.length};
      if (key.endsWith('.bz2')) {
        const {stdout} = await run('python3', ['-c',
          'import bz2,json,pathlib,sys; rows=bz2.decompress(pathlib.Path(sys.argv[1]).read_bytes()).splitlines(); [json.loads(row) for row in rows]; print(len(rows))', item.path]);
        row.documents = Number(stdout.trim());
        assert.equal(row.documents, 1000);
      }
      result.fixtures.push(row);
    }
    assert.equal(result.coldAttempts, 0);
    result.metrics = reader.metrics;
    result.success = true;
  } catch (error) {
    result.failure = {key: activeKey, code: /^[A-Z0-9_]+$/.test(error.code || '') ? error.code : error.name};
    process.exitCode = 1;
  } finally {
    await (store || reader)?.close();
    await fs.mkdir(path.dirname(output), {recursive: true, mode: 0o700});
    await fs.writeFile(output, JSON.stringify(result, null, 2), {mode: 0o600});
    console.log(JSON.stringify(result));
  }
})();

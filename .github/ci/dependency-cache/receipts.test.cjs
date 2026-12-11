'use strict';

const {test} = require('node:test');
const assert = require('node:assert/strict');
const {mkdtemp, readFile, rm, stat, writeFile} = require('node:fs/promises');
const {createHash} = require('node:crypto');
const {tmpdir} = require('node:os');
const path = require('node:path');
const {openLocalRecorder, readReceipt, isFreshEntry, reusableRecordingEntry, MAX_RECEIPT_BYTES, MAX_RECEIPT_ENTRIES} = require('./receipts.cjs');
const {startProxy} = require('./proxy.cjs');

test('an OCI HEAD followed by concurrent full and ranged GETs downloads the blob once', async t => {
  const dir = await mkdtemp(path.join(tmpdir(), 'head-then-get-'));
  t.after(() => rm(dir, {recursive: true, force: true}));
  const bytes = Buffer.from('oci-content');
  const digest = createHash('sha256').update(bytes).digest('hex');
  const key = `/v2/dockerhub/example/image/blobs/sha256:${digest}`;
  let downloads = 0;
  const recorder = await openLocalRecorder({receiptFile: path.join(dir, 'receipt'), fetchArtifact: async (requested, file) => {
    assert.equal(requested, key);
    downloads++;
    await writeFile(file, bytes);
    return {type: 'application/octet-stream', size: bytes.length, digest};
  }});
  const proxy = await startProxy({resolve: recorder.resolve});
  try {
    const head = await fetch(proxy.url + key, {method: 'HEAD'});
    assert.equal(head.headers.get('docker-content-digest'), `sha256:${digest}`);
    assert.equal((await head.arrayBuffer()).byteLength, 0);
    const [full, range] = await Promise.all([
      fetch(proxy.url + key), fetch(proxy.url + key, {headers: {range: 'bytes=1-3'}}),
    ]);
    assert.deepEqual(Buffer.from(await full.arrayBuffer()), bytes);
    assert.deepEqual(Buffer.from(await range.arrayBuffer()), bytes.subarray(1, 4));
    assert.equal(downloads, 1);
    assert.deepEqual(recorder.metrics, {originLookups: 1, originPayloadBytes: bytes.length});
  } finally { await proxy.close(); await recorder.close(); }
});

test('records the last real request time, coalesces, verifies observations, and sends no bytes or local path', async t => {
  const temp = await mkdtemp(path.join(tmpdir(), 'check-receipts-'));
  t.after(() => rm(temp, {recursive: true, force: true}));
  const receiptFile = path.join(temp, 'result', 'receipts.json');
  const clock = Date.now();
  let now = clock;
  const calls = [];
  const data = 'unpublished metadata';
  const digest = createHash('sha256').update(data).digest('hex');
  const good = '/maven/org/example/example.jar', missing = '/maven/org/example/missing.jar';
  const retry = '/raw/jdk/example.gz';
  const recorder = await openLocalRecorder({receiptFile, now: () => now, fetchArtifact: async (key, file) => {
    calls.push(key);
    now += 500;
    if (key === missing) return null;
    if (key === retry && calls.filter(k => k === retry).length === 1) throw new Error('temporary network failure');
    await writeFile(file, data);
    return {type: 'application/octet-stream', size: data.length, digest};
  }});
  const items = await Promise.all([recorder.resolve(good), recorder.resolve(good)]);
  assert.deepEqual(items[0], items[1]);
  assert.equal(await readFile(items[0].path, 'utf8'), data);
  assert.equal(await recorder.resolve(missing), null);
  await assert.rejects(recorder.resolve(retry), /temporary/);
  await recorder.resolve(retry);
  const lastAccess = now;
  assert.equal((await recorder.resolve(good)).path, items[0].path);
  assert.deepEqual(calls, [good, missing, retry, retry]);
  const entries = await recorder.close();
  assert.deepEqual(await recorder.close(), entries);
  assert.deepEqual(readReceipt(await readFile(receiptFile), now), entries);
  assert.deepEqual(entries.find(row => row.key === good), {key: good, accessed: lastAccess, digest});
  assert.deepEqual(entries.find(row => row.key === missing), {key: missing, accessed: clock + 500, missing: true});
  assert.equal(entries.find(row => row.key === retry).accessed, clock + 1500);
  await assert.rejects(stat(items[0].path), {code: 'ENOENT'});
  await assert.rejects(recorder.resolve(good), /closed/);
});

test('rejects extra fields, unsafe origins, duplicates, stale time, false digest or excessive input', () => {
  const now = Date.now();
  const initial = {key: '/maven/g/a.pom', accessed: now};
  assert.deepEqual(readReceipt(JSON.stringify([initial]), now), [initial]);
  for (const changes of [{size: 1024}, {path: '/private'}, {key: '/raw/127.0.0.1/x'}, {missing: false},
    {digest: 'sha256:broken'}, {accessed: 1}, {accessed: now + 600_000}, {missing: true, digest: 'a'.repeat(64)}]) {
    assert.throws(() => readReceipt(JSON.stringify([{...initial, ...changes}]), now));
  }
  assert.throws(() => readReceipt(JSON.stringify([initial, initial]), now), /Duplicate/);
  assert.throws(() => readReceipt(JSON.stringify(Array(MAX_RECEIPT_ENTRIES + 1).fill(null)), now), /count/);
  assert.throws(() => readReceipt(Buffer.alloc(MAX_RECEIPT_BYTES + 1), now), /size/);
  assert.throws(() => readReceipt('{"exports":["/raw/test/x"]}', now), /count/);
});

test('normal hosted recording uses published package metadata and known 404s without origin traffic', async t => {
  const dir = await mkdtemp(path.join(tmpdir(), 'cache-first-metadata-'));
  t.after(() => rm(dir, {recursive: true, force: true}));
  const metadata = {digest: 'a'.repeat(64), path: '/published/file', size: 1};
  const recorder = await openLocalRecorder({receiptFile: path.join(dir, 'receipt'),
    lookup: async key => key === '/npm/test' ? metadata : null,
    fetchArtifact: () => assert.fail('unexpected public origin download')});
  assert.deepEqual(await recorder.resolve('/npm/test'), metadata);
  assert.equal(await recorder.resolve('/pypi/simple/no-package'), null);
  const observations = await recorder.close();
  assert.equal(observations.length, 2);
});

test('AL2023 snapshot reads stay warm while mirror lists and negative results expire', () => {
  const snapshot = `/raw/al2023/core/guids/${'a'.repeat(64)}/x86_64/repodata/repomd.xml`;
  const mirror = '/raw/al2023/core/mirrors/latest/x86_64/mirror.list';
  const verifiedAt = 0;
  assert.equal(isFreshEntry({key: snapshot, verifiedAt}, 600_000), true);
  assert.equal(isFreshEntry({key: mirror, verifiedAt}, 600_000), false);
  assert.equal(isFreshEntry({key: snapshot, verifiedAt, missing: true}, 600_000), false);
});

test('offline misses fail the request and leave a path-only receipt for protected publication', async t => {
  const dir = await mkdtemp(path.join(tmpdir(), 'offline-receipt-'));
  t.after(() => rm(dir, {recursive: true, force: true}));
  const receiptFile = path.join(dir, 'requests.json');
  const key = '/maven/org/example/example.jar';
  const accessed = Date.now();
  const recorder = await openLocalRecorder({receiptFile, now: () => accessed, fetchArtifact: async () => {
    throw Object.assign(new Error('offline miss'), {code: 'UNPUBLISHED_DEPENDENCY'});
  }});
  await assert.rejects(recorder.resolve(key), {code: 'UNPUBLISHED_DEPENDENCY'});
  await assert.rejects(recorder.resolve(key), {code: 'UNPUBLISHED_DEPENDENCY'});
  await recorder.close();
  assert.deepEqual(readReceipt(await readFile(receiptFile)), [{key, accessed}]);
});

test('a recorded OCI HEAD observes the digest without restoring the layer until its first GET', async t => {
  const dir = await mkdtemp(path.join(tmpdir(), 'record-metadata-'));
  t.after(() => rm(dir, {recursive: true, force: true}));
  const data = Buffer.from('layer');
  const digest = createHash('sha256').update(data).digest('hex');
  const key = `/v2/dockerhub/library/test/blobs/sha256:${digest}`;
  const item = {digest, size: data.length, type: 'application/octet-stream'};
  let restores = 0;
  const recorder = await openLocalRecorder({receiptFile: path.join(dir, 'receipt'), lookup: async () => {
    restores++;
    const file = path.join(dir, 'layer');
    await writeFile(file, data);
    return {...item, path: file};
  }});
  const proxy = await startProxy({catalog: new Map([[key, item]]), observeMetadata: recorder.observeMetadata,
    resolve: recorder.resolve});
  t.after(proxy.close);
  assert.equal((await fetch(proxy.url + key, {method: 'HEAD'})).status, 200);
  assert.equal(restores, 0);
  for (let i = 0; i < 2; i++) assert.deepEqual(Buffer.from(await (await fetch(proxy.url + key)).arrayBuffer()), data);
  assert.equal(restores, 1);
  const rows = await recorder.close();
  assert.deepEqual(rows.map(({key, digest}) => ({key, digest})), [{key, digest}]);
});


test('recording workers reuse published indexes until publisher refresh while misses expire normally', () => {
  const entry = {key: '/npm/example', verifiedAt: 0, accessed: 600_000};
  assert.equal(isFreshEntry(entry, 600_000), false);
  assert.equal(reusableRecordingEntry(entry, 600_000), true);
  assert.equal(reusableRecordingEntry({...entry, missing: true}, 600_000), false);
  assert.equal(reusableRecordingEntry(entry, 86_400_000), false);
});

test('recorders reuse a published negative release plugin marker while the publisher rechecks it', () => {
  const key = '/maven/example/example.gradle.plugin/1.0/example.gradle.plugin-1.0.jar';
  const entry = {key, missing: true, verifiedAt: 0};
  assert.equal(isFreshEntry(entry, 600_000), false);
  assert.equal(reusableRecordingEntry(entry, 600_000), true);
  assert.equal(reusableRecordingEntry(entry, 86_400_000), false);
  assert.equal(reusableRecordingEntry({...entry, key: key.replace('/1.0/', '/1.0-SNAPSHOT/')}, 600_000), false);
});

test('workers reuse release image tags for at most a day while the publisher refreshes them', () => {
  const prefix = '/v2/dockerhub/testcontainers/ryuk/manifests/';
  const entry = {key: prefix + '0.8.1', verifiedAt: 0};
  assert.equal(isFreshEntry(entry, 600_000), false);
  assert.equal(reusableRecordingEntry(entry, 600_000), true);
  assert.equal(reusableRecordingEntry(entry, 86_400_000), false);
  for (const tag of ['2', '2.8', 'latest', 'v1.31.6-k3s1', '2.4.66-alpine']) {
    const version = {...entry, key: prefix + tag};
    assert.equal(reusableRecordingEntry(version, 600_000), true);
    assert.equal(reusableRecordingEntry(version, 86_400_000), false);
  }
  assert.equal(reusableRecordingEntry({...entry, key: prefix + 'custom'}, 600_000), false);
  assert.equal(reusableRecordingEntry({...entry, missing: true}, 600_000), false);
});

test('cached Maven artifact absences require an existing release POM for extended reuse', () => {
  const base = '/maven/org/example/demo/1.2.3/demo-1.2.3';
  const catalog = new Map([[base + '.pom', {digest: 'a'.repeat(64)}]]);
  for (const ext of ['.jar', '.module']) {
    const entry = {key: base + ext, verifiedAt: 0, missing: true};
    assert.equal(reusableRecordingEntry(entry, 600_000, catalog), true);
    assert.equal(reusableRecordingEntry(entry, 600_000, new Map()), false);
    assert.equal(reusableRecordingEntry(entry, 86_400_000, catalog), false);
  }
});

test('AL2023 RPMs remain fresh only when the content matches the blobstore digest', () => {
  const digest = 'a'.repeat(64);
  const key = `/raw/al2023/blobstore/${digest}/curl.x86_64.rpm`;
  const entry = {key, digest, verifiedAt: 0};
  assert.equal(isFreshEntry(entry, 86_400_000), true);
  assert.equal(isFreshEntry({...entry, digest: 'b'.repeat(64)}, 86_400_000), false);
  assert.equal(isFreshEntry({...entry, missing: true}, 86_400_000), false);
});

test('recorders reuse verified Alpine release packages within the publisher refresh window', () => {
  const key = '/raw/alpine/v3.24/community/x86_64/shadow-4.20.4-r0.apk';
  const entry = {key, verifiedAt: 0};
  assert.equal(reusableRecordingEntry(entry, 600_000), true);
  assert.equal(isFreshEntry(entry, 600_000), false);
  assert.equal(reusableRecordingEntry(entry, 86_400_000), false);
  assert.equal(reusableRecordingEntry({...entry, missing: true}, 600_000), false);
  assert.equal(reusableRecordingEntry({...entry, key: key.replace('/v3.24/', '/edge/')}, 600_000), false);
});

test('normal readers reuse all pinned Node archives beyond the metadata freshness window', async () => {
  const {pinnedRawDigest, validateKey} = require('./proxy.cjs');
  const {openReadStore} = require('./openartifact/cold.cjs');
  const keys = ['darwin-arm64', 'darwin-x64', 'linux-arm64', 'linux-x64']
    .map(platform => `/raw/node/v22.14.0/node-v22.14.0-${platform}.tar.gz`);
  const entries = keys.map(key => ({key, digest: pinnedRawDigest(key), size: 123, verifiedAt: 0}));
  let reads = 0;
  const store = await openReadStore({
    openReader: async () => ({entries, resolve: async key => {reads++; return entries.find(entry => entry.key === key);}}),
    cold: {resolve: () => assert.fail('pinned archive must not be fetched upstream again')},
    reportMiss: () => assert.fail('published archive must not be a cache miss'),
  });
  assert.equal(store.entries.length, keys.length);
  for (const entry of entries) {
    assert.match(entry.digest, /^[a-f0-9]{64}$/);
    assert.equal(validateKey(entry.key), entry.key);
    assert.equal(isFreshEntry(entry, 86_400_000), true);
    assert.equal(isFreshEntry({...entry, missing: true}, 86_400_000), false);
    assert.deepEqual(await store.resolve(entry.key), entry);
  }
  assert.equal(reads, keys.length);
  for (const key of [keys[0].replace('darwin-arm64', 'darwin-unknown'), keys[0].replaceAll('22.14.0', '22.15.0')]) {
    assert.equal(pinnedRawDigest(key), undefined);
    assert.equal(isFreshEntry({key, verifiedAt: 0}, 86_400_000), false);
    assert.throws(() => validateKey(key), /Unpinned Node.js distribution/);
  }
});

test('normal readers reuse pinned benchmark fixtures after the mutable metadata window', async () => {
  const {pinnedRawDigest} = require('./proxy.cjs');
  const {openReadStore} = require('./openartifact/cold.cjs');
  const keys = [
    '/benchmark/corpora/geonames/documents-2-1k.json.bz2',
    '/benchmark/corpora/nested/documents-1k.json.bz2',
    '/benchmark/corpora/nyc_taxis/documents-1k.json.bz2',
    ...['18', '19', '20', '21', '22', '23', '24'].map(day =>
      `/benchmark/corpora/http_logs/documents-${day}1998-1k.json.bz2`),
    '/benchmark/workloads/fc64258a9b2ed2451423d7758ca1c5880626c520.tar.gz',
    '/sample-cdk/5f3e2b7d7459f7435bd9a1539ff7360663dded6f.tar.gz',
    '/k6-operator/3f43f7a5915587851f27063b8e28694a29a53f43',
  ];
  const entries = keys.map(key => ({key, digest: pinnedRawDigest(key), size: 123, verifiedAt: 0}));
  let reads = 0;
  const store = await openReadStore({
    openReader: async () => ({entries, resolve: async key => {reads++; return entries.find(entry => entry.key === key);}}),
    cold: {resolve: () => assert.fail('published pinned fixture must not be fetched upstream again')},
    reportMiss: () => assert.fail('published fixture must not be a cache miss'),
  });
  assert.equal(store.entries.length, keys.length);
  for (const entry of entries) {
    assert.match(entry.digest, /^[a-f0-9]{64}$/);
    assert.equal(isFreshEntry(entry, 86_400_000), true);
    assert.equal(isFreshEntry({...entry, missing: true}, 86_400_000), false);
    assert.deepEqual(await store.resolve(entry.key), entry);
  }
  assert.equal(reads, keys.length);
  for (const key of ['/benchmark/corpora/geonames/documents-2-1k.json.offset',
    '/benchmark/corpora/geonames/unknown-1k.json.bz2']) {
    assert.equal(pinnedRawDigest(key), undefined);
    assert.equal(isFreshEntry({key, verifiedAt: 0}, 86_400_000), false);
    assert.equal(isFreshEntry({key, missing: true, verifiedAt: 0}, 86_400_000), false);
  }
});

test('serve verified mutable metadata during a registry outage while surfacing integrity failures', async () => {
  const {openReadStore} = require('./openartifact/cold.cjs');
  const entry = {key: '/pypi/simple/filelock/', digest: 'a'.repeat(64), verifiedAt: Date.now() - 12 * 3600_000};
  for (const status of [404, 429, 503, 403, 'UND_ERR_CONNECT_TIMEOUT']) {
    const store = await openReadStore({openReader: async () => ({entries: [entry], resolve: async () => entry}),
      cold: {resolve: async () => {
        if (status === 404) return null;
        if (status === 'UND_ERR_CONNECT_TIMEOUT') throw new TypeError('fetch failed', {cause: {code: status}});
        throw Object.assign(new Error('refresh refused'), {status});
      }}});
    if (status === 403) await assert.rejects(store.resolve(entry.key), /refresh refused/);
    else assert.equal(await store.resolve(entry.key), entry);
  }
});

'use strict';

const { createHash, randomUUID } = require('node:crypto');
const { createReadStream, createWriteStream, promises: fs } = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { Transform } = require('node:stream');
const { pipeline } = require('node:stream/promises');
const { setTimeout: delay } = require('node:timers/promises');

// Gradle hashes task inputs; the publisher hashes the serialized task output independently.
const mainScope = {prefix: 'migrations-gradle-output-v1-', branch: 'refs/heads/main'};

function cacheScope() {
  const trial = process.env.CI_GRADLE_CACHE_TRIAL;
  if (!trial) return mainScope;
  const branch = process.env.GITHUB_REF;
  const sha = process.env.GITHUB_SHA;
  if (process.env.GITHUB_EVENT_NAME !== 'workflow_dispatch' || !branch?.startsWith('refs/heads/') ||
      branch === mainScope.branch || !/^[0-9]{1,20}$/.test(trial) || !/^[a-f0-9]{40}$/.test(sha))
    throw new Error('Gradle cache trials require a manually dispatched non-main branch and numeric trial ID');
  return {branch, prefix: `migrations-gradle-trial-${sha}-${trial}-`};
}
const route = /^\/gradle-build-cache\/([0-9a-f]{32,64})$/;
const maxBytes = 128 * 1024 ** 2;
const localLimit = 2 * 1024 ** 3;
const cachePath = (key) => `.migrations-public-dependency-cache-v1/gradle/${key}`;
const allowed = () =>
  process.env.GITHUB_REF === 'refs/heads/main' &&
  ['push', 'schedule', 'workflow_dispatch'].includes(process.env.GITHUB_EVENT_NAME);

async function inventory(repo, token, request = fetch, {prefix, branch} = mainScope) {
  if (!/^[\w.-]+\/[\w.-]+$/.test(repo)) throw new Error('Missing repository for Gradle cache discovery');
  const keys = new Map();
  const matchKey = new RegExp(`^${prefix}([a-f0-9]{32,64})-([a-f0-9]{64})(?:-native-([0-9]{1,9}))?$`);
  for (let page = 1; page <= 100; page++) {
    const entries = await require('./cache-metadata.cjs').listMainCaches({
      repository: repo,
      prefix, branch,
      page,
      sort: 'last_accessed_at',
      token,
      request,
    });
    for (const row of entries) {
      const parsed = matchKey.exec(row.key);
      if (!parsed || row.ref !== branch || keys.has(parsed[1])) continue;
      if (!parsed[3]) keys.set(parsed[1], parsed[2]);
      else if (Number(parsed[3]) <= maxBytes) keys.set(parsed[1], {digest: parsed[2], bytes: Number(parsed[3])});
    }
    if (entries.length < 100) break;
  }
  return keys;
}

const indexPrefix = 'migrations-gradle-catalog-v1-';
const indexMember = '.migrations-public-dependency-cache-v1/gradle-index.json';
const indexDigest = data => createHash('sha256').update(data).digest('hex');

async function publishInventory() {
  if (!allowed()) throw new Error('Gradle inventory publication requires main');
  const keys = await inventory(process.env.GITHUB_REPOSITORY, process.env.INPUT_CATALOG_TOKEN);
  const data = JSON.stringify([...keys]);
  await fs.mkdir(path.dirname(indexMember), {recursive: true});
  await fs.writeFile(indexMember, data);
  try {
    const toolkit = await require('./github-store.cjs').loadToolkit();
    const key = indexPrefix + indexDigest(data);
    const id = await toolkit.saveCache([indexMember], key);
    if (id < 0 && await toolkit.restoreCache([indexMember], key, [], {lookupOnly: true}) !== key)
      throw new Error('Gradle inventory was not saved to GitHub Actions Cache');
    console.log(`Gradle inventory contains ${keys.size} entries (cache ID ${id})`);
  } finally { await fs.rm(indexMember, {force: true}); }
}

async function readInventory(toolkit, scope) {
  const repo = process.env.GITHUB_REPOSITORY;
  const token = process.env.INPUT_CATALOG_TOKEN;
  if (scope === mainScope) {
    const rows = await require('./cache-metadata.cjs').listMainCaches({repository: repo, prefix: indexPrefix, token});
    const key = rows.find(row => /^[a-f0-9]{64}$/.test(row.key.slice(indexPrefix.length)) && row.key.startsWith(indexPrefix))?.key;
    if (key) {
      const file = path.join(os.tmpdir(), randomUUID());
      try {
        if (await toolkit.restoreCache([indexMember], key, [], {destination: file}) === key) {
          const data = await fs.readFile(file);
          if (indexPrefix + indexDigest(data) !== key) throw new Error('Gradle inventory digest mismatch');
          return new Map(JSON.parse(data));
        }
      } finally { await fs.rm(file, {force: true}); }
    }
  }
  return inventory(repo, token, fetch, scope);
}

async function streamFile(stream, file, limit) {
  const hash = createHash('sha256');
  let bytes = 0;
  const count = new Transform({
    transform(chunk, encoding, next) {
      bytes += chunk.length;
      if (bytes > limit)
        return next(Object.assign(new Error('Gradle output exceeds size limit'), { status: 413 }));
      hash.update(chunk);
      next(null, chunk);
    },
  });
  await pipeline(stream, count, createWriteStream(file, { mode: 0o600, flags: 'wx' }));
  return { bytes, digest: hash.digest('hex') };
}

async function openBuildCache({
  mode,
  trusted = allowed(),
  toolkit,
  getInventory,
  preloadInventory = false,
  artifactTransport,
  workspace = process.cwd(),
} = {}) {
  const scope = cacheScope();
  const {prefix} = scope;
  const write = scope === mainScope ? mode === 'record' && trusted : process.env.CI_GRADLE_CACHE_TRIAL_PHASE === 'cold';
  const pending = new Map(),
    local = new Map();
  let keys,
    used = 0,
    nextWrite = 0;
  const metrics = { hits: 0, misses: 0, saved: 0, restoredBytes: 0 };
  const catalog = () =>
    (keys ||= getInventory
      ? getInventory()
      : readInventory(toolkit, scope));
  // Discovery pages through repository metadata. Finish it before Gradle starts
  // its HTTP read timeout on the first task output request.
  if (preloadInventory || artifactTransport?.setGradleOutputs) {
    const entries = await catalog();
    artifactTransport?.setGradleOutputs?.(Array.from(entries, ([key, entry]) => ({key, entry}))
      .filter(({entry}) => typeof entry === 'object').map(({key, entry}) => ({key, ...entry})));
  }
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'gradle-output-'));
  async function lookup(key) {
    if (local.has(key)) return local.get(key);
    const digest = (await catalog()).get(key);
    if (typeof digest === 'object' && digest) return artifactTransport ? {...digest, native: true} : null;
    if (!digest || used + maxBytes > localLimit) return null;
    const file = path.join(dir, randomUUID());
    const entry = prefix + key + '-' + digest;
    used += maxBytes;
    let kept = 0;
    try {
      if (
        (await toolkit.restoreCache([cachePath(key)], entry, [], { maxBytes, destination: file })) !== entry
      ) {
        // The REST inventory can outlive an evicted archive. Let this writer
        // publish the rebuilt task output after Gradle receives the miss.
        (await catalog()).delete(key);
        return null;
      }
      const st = await fs.lstat(file);
      if (!st.isFile() || st.size > maxBytes) throw new Error('Invalid Gradle output file');
      const hash = createHash('sha256');
      for await (const bytes of createReadStream(file)) hash.update(bytes);
      if (hash.digest('hex') !== digest)
        throw new Error('Restored Gradle output digest differs from protected main');
      await artifactTransport?.putGradleOutput(key, {file, bytes: st.size, digest});
      kept = st.size;
      metrics.restoredBytes += kept;
      const item = { file, bytes: kept, digest };
      local.set(key, item);
      return item;
    } finally {
      used += kept - maxBytes;
      if (!kept && !local.has(key)) await fs.rm(file, { force: true });
    }
  }
  async function save(key, req) {
    if (local.has(key) || (await catalog()).has(key)) {
      req.resume();
      return;
    }
    if (used + maxBytes > localLimit)
      throw Object.assign(new Error('Gradle output budget reached'), { status: 413 });
    used += maxBytes;
    const file = path.join(dir, randomUUID());
    const member = cachePath(key);
    const staging = path.join(workspace, member);
    let kept = 0;
    try {
      const item = await streamFile(req, file, maxBytes);
      await artifactTransport?.putGradleOutput(key, {file, ...item});
      const native = scope === mainScope && Boolean(artifactTransport?.setGradleOutputs);
      const remote = prefix + key + '-' + item.digest + (native ? `-native-${item.bytes}` : '');
      // Limit concurrent publishers' total traffic; ordinary reads of absent tasks do no archive lookups.
      const when = Math.max(nextWrite, Date.now());
      nextWrite = when + 1000;
      if (when > Date.now()) await delay(when - Date.now());
      await fs.mkdir(path.dirname(staging), { recursive: true, mode: 0o700 });
      if (native) await fs.writeFile(staging, item.digest);
      else await fs.copyFile(file, staging);
      if (
        (await toolkit.saveCache([member], remote)) < 0 &&
        (await toolkit.restoreCache([member], remote, [], { lookupOnly: true })) !== remote
      )
        throw new Error('Gradle output publication failed');
      kept = item.bytes;
      metrics.saved++;
      (await catalog()).set(key, item.digest);
      local.set(key, { file, ...item });
    } finally {
      used += kept - maxBytes;
      await fs.rm(staging, { force: true });
      if (!local.has(key)) await fs.rm(file, { force: true });
    }
  }
  async function serial(key, fn) {
    const prior = pending.get(key);
    const operation = (prior || Promise.resolve()).catch(() => {}).then(fn);
    pending.set(key, operation);
    try {
      return await operation;
    } finally {
      if (pending.get(key) === operation) pending.delete(key);
    }
  }
  async function handle(req, res) {
    const match = route.exec(req.url);
    if (!match) return false;
    const key = match[1];
    try {
      if (req.method === 'PUT') {
        if (!write) {
          req.resume();
          res.writeHead(403).end();
          return true;
        }
        await serial(key, () => save(key, req));
        res.writeHead(200).end();
        return true;
      }
      if (req.method !== 'GET' && req.method !== 'HEAD') {
        res.writeHead(405).end();
        return true;
      }
      const item = await serial(key, () => lookup(key));
      if (!item) {
        metrics.misses++;
        res.writeHead(404).end();
        return true;
      }
      if (artifactTransport) {
        const response = await artifactTransport.getGradleOutput(key, req.method);
        if (item.native && [404, 500, 502, 503, 504].includes(response.status)) {
          await response.body?.cancel();
          (await catalog()).delete(key);
          metrics.misses++;
          res.writeHead(404).end();
          return true;
        }
        if (response.status !== 200 || response.headers.get('x-checksum-sha256') !== item.digest) {
          await response.body?.cancel();
          throw new Error('OpenArtifact Gradle output verification failed');
        }
        res.writeHead(200, {'content-length': item.bytes, 'content-type': 'application/octet-stream'});
        if (response.body) await pipeline(response.body, res);
        else res.end();
        if (item.native && req.method === 'GET') metrics.restoredBytes += item.bytes;
        metrics.hits++;
        return true;
      }
      metrics.hits++;
      res.writeHead(200, { 'content-length': item.bytes, 'content-type': 'application/octet-stream' });
      if (req.method === 'HEAD') res.end();
      else await pipeline(createReadStream(item.file), res);
    } catch (e) {
      if (res.headersSent) res.destroy();
      else res.writeHead(e.status || 502).end();
    }
    return true;
  }
  return {
    handle,
    write,
    metrics,
    async close() {
      await Promise.allSettled(pending.values());
      await fs.rm(dir, { recursive: true, force: true });
    },
  };
}
module.exports = { openBuildCache, inventory, publishInventory };

if (require.main === module) publishInventory().catch(error => { console.error(error.message); process.exitCode = 1; });

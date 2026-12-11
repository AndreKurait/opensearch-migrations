'use strict';

const {spawn} = require('node:child_process');
const {createHash, randomUUID} = require('node:crypto');
const fs = require('node:fs/promises');
const path = require('node:path');
const {Readable, Transform} = require('node:stream');
const {pipeline} = require('node:stream/promises');
const {setTimeout: sleep} = require('node:timers/promises');
const {pathToFileURL} = require('node:url');
const {onHostedMac, requestGitHub} = require('./darwin-cache-transport.cjs');
const {startTiming} = require('./restore-timing.cjs');

const INDEX_BYTES = 32 * 1024 * 1024;
const MAX_OBJECT_BYTES = 5_000_000_000;
const validMember = (file) =>
  typeof file === 'string' &&
  file.length <= 2048 &&
  file.split('/').every((part) => /^[a-zA-Z0-9_.-]+$/.test(part) && part !== '.' && part !== '..');

function finished(child) {
  return new Promise((resolve, reject) => {
    child.once('error', reject);
    child.once('close', (code, signal) =>
      code === 0 ? resolve() : reject(new Error(`Dependency cache archive rejected (${signal || code})`)),
    );
  });
}

// The only destination is chosen by the trusted caller. A member name in the archive never selects a file to create.
async function extractOne(input, member, destination, maxBytes) {
  if (
    !validMember(member) ||
    !path.isAbsolute(destination) ||
    !Number.isSafeInteger(maxBytes) ||
    maxBytes < 0 ||
    maxBytes > MAX_OBJECT_BYTES
  )
    throw new Error('Invalid cache extraction bounds');
  const privateDir = await fs.mkdtemp(path.join(path.dirname(destination), '.migrations-cache-restore-'));
  const staged = path.join(privateDir, randomUUID());
  // zstd bounds its window before allocating decompression memory. The validating reader bounds expanded content, headers and padding.
  const zstd = spawn('zstd', ['-d', '-q', '-c', '--long=30'], {
    stdio: ['pipe', 'pipe', 'ignore'],
    // Standard macOS hosted images ship zstd in Homebrew. Never inherit a candidate-controlled PATH.
    env: {PATH: process.platform === 'darwin' ? '/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin' : '/usr/bin:/bin'},
  });
  const parser = spawn(
    'python3',
    ['-I', path.join(__dirname, 'github-restore.py'), member, staged, String(maxBytes)],
    {stdio: ['pipe', 'ignore', 'ignore'], env: {PATH: '/usr/bin:/bin'}},
  );
  const ceiling = maxBytes + Math.ceil(maxBytes / 128) + 1024 * 1024;
  let received = 0;
  const bounded = new Transform({
    transform(chunk, _, cb) {
      received += chunk.length;
      cb(received > ceiling ? new Error('Compressed dependency cache entry exceeds its bound') : null, chunk);
    },
  });
  // Attach pipeline error handling in the same turn as adapting the HTTP response.
  const source = input instanceof Readable ? input : Readable.fromWeb(input);
  const tasks = [
    finished(zstd),
    finished(parser),
    pipeline(source, bounded, zstd.stdin),
    pipeline(zstd.stdout, parser.stdin),
  ];
  try {
    await Promise.all(tasks);
    await fs.link(staged, destination); // Atomic, same filesystem, no overwrite or symlink following at destination.
  } finally {
    source.destroy();
    zstd.kill();
    parser.kill();
    await Promise.allSettled(tasks);
    await fs.rm(privateDir, {recursive: true, force: true});
  }
}

let toolkitInternals;
async function internals() {
  // v6.3.0 exposes save/restore but no safe download-only API. Use its version calculation and authenticated v2 metadata client, pinned by package-lock.
  const lib = path.join(__dirname, 'node_modules', '@actions', 'cache');
  toolkitInternals ||= Promise.all(
    ['cacheUtils.js', 'config.js', '../generated/results/api/v1/cache.twirp-client.js'].map(
      (file) => import(pathToFileURL(path.join(lib, 'lib/internal', file)).href),
    ),
  );
  return toolkitInternals;
}

async function cacheVersionCalculator() {
  const [utils] = await internals();
  const compression = await utils.getCompressionMethod();
  if (!['zstd', 'zstd-without-long'].includes(compression)) throw new Error('GitHub dependency caches require zstd');
  return paths => utils.getCacheVersion(paths, compression, false);
}

async function cacheDownload(paths, key, restoreKeys) {
  const [utils, config, generated] = await internals();
  if (!config.isCacheReadable(config.getCacheMode())) return {ok: false};
  if (config.getCacheServiceVersion() !== 'v2') throw new Error('GitHub dependency caches require cache service v2');
  const version = (await cacheVersionCalculator())(paths);
  const serviceURL = new URL(config.getCacheServiceURL());
  try {
    if (serviceURL.protocol !== 'https:' || serviceURL.username || serviceURL.password || serviceURL.port ||
        !/\.(actions\.githubusercontent\.com|githubapp\.com)$/.test(serviceURL.hostname))
      throw new Error('Unexpected GitHub cache service endpoint');
    const client = new generated.CacheServiceClientJSON({
      async request(service, method, contentType, data) {
        const endpoint = new URL(`/twirp/${service}/${method}`, serviceURL);
        const options = {method: 'POST', redirect: 'error',
          headers: {'Content-Type': contentType, Authorization: `Bearer ${utils.getRuntimeToken()}`},
          body: JSON.stringify(data), signal: AbortSignal.timeout(45_000)};
        const response = onHostedMac() ? await requestGitHub(endpoint, 'metadata', options) : await fetch(endpoint, options);
        if (!response.ok) {
          const seconds = response.headers.get('retry-after');
          await response.body?.cancel();
          throw Object.assign(new Error('Cache metadata HTTP error'), {code: `HTTP_${response.status}`,
            retryAfterMs: /^\d{1,3}$/.test(seconds) ? Number(seconds) * 1000 : undefined});
        }
        return response.json();
      },
    });
    return await client.GetCacheEntryDownloadURL({key, restoreKeys, version});
  } catch (error) {
    throw safeFailure(serviceURL.hostname, 'metadata', error);
  }
}

function metadataErrorCode(error) {
  // The toolkit RPC client wraps RateLimitError in a plain Error and drops its headers.
  if (/^Failed to GetCacheEntryDownloadURL: Rate limited: Failed request: \(429\)/.test(error?.message)) return 'HTTP_429';
  return error?.cause?.code || error?.code;
}

function safeFailure(host, phase, error) {
  const codes = [error?.cause?.code, error?.code, error?.name].filter(value => typeof value === 'string' && /^[a-z0-9_]{1,40}$/i.test(value));
  const reason = `Cache ${phase} at ${host} failed (${codes.join(',') || 'rejected'}).`;
  console.warn(reason);
  return Object.assign(new Error(reason), {code: metadataErrorCode(error), retryAfterMs: error.retryAfterMs});
}

// Retain useful provider diagnostics without copying signed URLs, response bodies,
// or arbitrary headers into CI logs. This supplements, never replaces, the warning.
function httpEvidence(data, attempt, started, key) {
  const evidence = {objectId: createHash('sha256').update(String(key)).digest('hex'),
    attempt, status: data.status, startedAt: new Date(started).toISOString(),
    elapsedMs: Date.now() - started};
  for (const [header, field, pattern] of [
    ['x-ms-error-code', 'serviceErrorCode', /^[A-Za-z][A-Za-z0-9]{0,79}$/],
    ['x-ms-request-id', 'serviceRequestId', /^[a-fA-F0-9-]{1,64}$/],
    ['retry-after', 'retryAfterSeconds', /^[0-9]{1,8}$/],
  ]) {
    const value = data.headers.get(header);
    if (value && pattern.test(value)) evidence[field] = value;
  }
  console.info(`Dependency cache HTTP evidence ${JSON.stringify(evidence)}`);
}

const downloadArchive = (url, options) => onHostedMac() ? requestGitHub(url, 'archive', options) : fetch(url, options);

async function safeRestore(
  paths,
  primaryKey,
  restoreKeys = [],
  {lookupOnly = false, maxBytes = INDEX_BYTES, destination, download = cacheDownload,
    request = downloadArchive, delay = sleep} = {},
) {
  if (paths.length !== 1 || !validMember(paths[0]))
    throw new Error('Expected a single relative cache member');
  let response;
  for (let attempt = 1; attempt <= 5; attempt++) {
    const timing = startTiming(primaryKey, 'metadata', attempt);
    try {
      response = await download(paths, primaryKey, restoreKeys);
      timing('success');
      break;
    } catch (error) {
      timing('failure');
      // Metadata is needed before the archive retry loop can help. Retry only
      // transient service/transport failures; credentials and misses stay terminal.
      const code = metadataErrorCode(error);
      if (attempt === 5 || !/^(HTTP_(408|429|5\d\d)|ETIMEDOUT|ECONNRESET|ENETUNREACH|EHOSTUNREACH|EAI_AGAIN)$/.test(code))
        throw error;
      // GitHub meters lookups per minute. Spread throttled jobs across the next window.
      if (code === 'HTTP_429') {
        const reset = error.retryAfterMs;
        await delay(Number.isFinite(reset) ? Math.max(1000, reset) + Math.floor(Math.random() * 1000)
          : 60_000 + Math.floor(Math.random() * 15_000));
      } else await delay(1000 * 2 ** (attempt - 1));
    }
  }
  if (!response.ok) return undefined;
  if (
    response.matchedKey !== primaryKey &&
    !restoreKeys.some((prefix) => response.matchedKey.startsWith(prefix))
  )
    return undefined;
  if (lookupOnly) return response.matchedKey;
  const url = new URL(response.signedDownloadUrl);
  if (url.protocol !== 'https:' || url.username || url.password) throw new Error('Invalid cache archive URL');
  for (let attempt = 1; attempt <= 5; attempt++) {
    let retryAfter = 0;
    const started = Date.now();
    const timing = startTiming(primaryKey, 'archive', attempt);
    try {
      const data = await request(url, {redirect: 'error', signal: AbortSignal.timeout(15 * 60 * 1000)});
      if (!data.ok || !data.body) {
        httpEvidence(data, attempt, started, primaryKey);
        const header = data.headers.get('retry-after');
        retryAfter = header === null ? 0 :
          /^\d+$/.test(header) ? Number(header) * 1000 : Date.parse(header) - Date.now();
        await data.body?.cancel();
        throw Object.assign(new Error('Cache archive HTTP error'), {code:`HTTP_${data.status}`});
      }
      await extractOne(data.body, paths[0], destination || path.resolve(paths[0]), maxBytes);
      timing('success');
      break;
    } catch (error) {
      timing('failure');
      const failure = safeFailure(url.hostname, 'archive', error);
      if (attempt === 5 || error.code === 'EEXIST' || /^HTTP_4(?!08|29)/.test(error.code)) throw failure;
      await delay(Math.min(30_000, Math.max(1000 * 2 ** (attempt - 1), Number.isFinite(retryAfter) ? retryAfter : 0)));
    }
  }
  return response.matchedKey;
}
module.exports = {safeRestore, extractOne, INDEX_BYTES, cacheVersionCalculator};

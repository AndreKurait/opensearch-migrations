'use strict';

const assert = require('node:assert/strict');
const {execFile} = require('node:child_process');
const {createHash} = require('node:crypto');
const {createReadStream} = require('node:fs');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const {promisify} = require('node:util');
const test = require('node:test');
const {extractOne, safeRestore} = require('./github-restore.cjs');
const run = promisify(execFile);
const signed = 'https://cache.example.invalid/download';

async function fixture(t) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'checked-cache-archive-'));
  t.after(() => fs.rm(dir, {recursive: true, force: true}));
  const member = `.migrations-public-dependency-cache-v1/blobs/object-${'a'.repeat(64)}`;
  await fs.mkdir(path.dirname(path.join(dir, member)), {recursive: true});
  await fs.writeFile(path.join(dir, member), 'ordinary public cache bytes');
  await fs.writeFile(path.join(dir, 'extra'), 'second regular file');
  async function archive(names, output) {
    const flags = process.platform === 'darwin' ? ['--no-mac-metadata', '--no-xattrs'] : [];
    await run('tar', [...flags, '--posix', '-C', dir, '--use-compress-program=zstd -q', '-cf', output, ...names], {env: {...process.env, COPYFILE_DISABLE: '1'}});
  }
  const source = path.join(dir, 'fixture.tar.zst');
  await archive([member], source);
  return {dir, member, archive, source};
}

test('stream valid GNU POSIX/zstd archives with a PAX filename into a new private file', async (t) => {
  const {dir, member, source} = await fixture(t);
  const dest = path.join(dir, 'public.bin');
  const dump = await fs.readFile(source);
  const key = 'exact-public-key';
  let options;
  const matched = await safeRestore([member], key, [], {
    destination: dest,
    maxBytes: 27,
    download: async () => ({ok: true, matchedKey: key, signedDownloadUrl: signed}),
    request: async (url, opts) => {
      assert.equal(url.toString(), signed);
      options = opts;
      return new Response(dump);
    },
  });
  assert.equal(matched, key);
  assert.equal(options.redirect, 'error');
  assert.equal(await fs.readFile(dest, 'utf8'), 'ordinary public cache bytes');
  assert.equal((await fs.stat(dest)).mode & 0o777, 0o600);
});

test('reject extra members, unexpected names, links, and oversized regular files before exposing any destination', async (t) => {
  const {dir, member, archive, source} = await fixture(t);
  const dest = path.join(dir, 'output');
  await assert.rejects(extractOne(createReadStream(source), member, dest, 4));
  await assert.rejects(extractOne(createReadStream(source), 'different', dest, 100));
  for (const names of [
    [member, 'extra'],
    ['extra', member],
    [member, member],
  ]) {
    await archive(names, source);
    await assert.rejects(extractOne(createReadStream(source), member, dest, 100));
  }
  await fs.symlink('extra', path.join(dir, 'link'));
  await archive(['link'], source);
  await assert.rejects(extractOne(createReadStream(source), 'link', dest, 100));
  await assert.rejects(fs.stat(dest), {code: 'ENOENT'});
});

test('existing destination is never overwritten and mismatch/lookup-only never downloads', async (t) => {
  const {dir, member, source} = await fixture(t);
  const dest = path.join(dir, 'keep');
  await fs.writeFile(dest, 'keep');
  await assert.rejects(extractOne(createReadStream(source), member, dest, 100), {code: 'EEXIST'});
  assert.equal(await fs.readFile(dest, 'utf8'), 'keep');
  const lookup = {
    download: async () => ({ok: true, matchedKey: 'other', signedDownloadUrl: signed}),
    request: () => assert.fail('Should not fetch'),
  };
  assert.equal(await safeRestore([member], 'wanted', [], lookup), undefined);
  assert.equal(await safeRestore([member], 'other', [], {...lookup, lookupOnly: true}), 'other');
});


test('archive failure reports only backend hostname and HTTP status', async (t) => {
  const {dir, member} = await fixture(t);
  const log = t.mock.method(console, 'warn', () => {});
  const secret = 'fixture-signature-never-logged';
  await assert.rejects(safeRestore([member], 'wanted', [], {
    destination: path.join(dir, 'dest'),
    download: async () => ({ok: true, matchedKey: 'wanted', signedDownloadUrl: `${signed}?sig=${secret}`}),
    request: async () => new Response('denied', {status: 403}),
  }), {message: 'Cache archive at cache.example.invalid failed (HTTP_403,Error).'});
  assert.equal(log.mock.calls.length, 1);
  assert.equal(log.mock.calls[0].arguments[0], 'Cache archive at cache.example.invalid failed (HTTP_403,Error).');
});

test('an archive response interrupted before extraction rejects only that restore', async (t) => {
  const {dir, member} = await fixture(t);
  const destination = path.join(dir, 'dest');
  await assert.rejects(safeRestore([member], 'wanted', [], {
    destination,
    delay: async () => {},
    download: async () => ({ok: true, matchedKey: 'wanted', signedDownloadUrl: signed}),
    request: async () => new Response(new ReadableStream({
      start(controller) { controller.error(new TypeError('terminated')); },
    })),
  }), /Cache archive at cache.example.invalid failed/);
  await assert.rejects(fs.stat(destination), {code: 'ENOENT'});
});

test('HTTP evidence records bounded provider fields without response secrets or changing failure warnings', async (t) => {
  const {dir, member} = await fixture(t);
  const info = t.mock.method(console, 'info', () => {});
  const warnings = t.mock.method(console, 'warn', () => {});
  let attempts = 0;
  await assert.rejects(safeRestore([member], 'wanted', [], {
    destination: path.join(dir, 'dest'),
    delay: async () => {},
    download: async () => ({ok: true, matchedKey: 'wanted', signedDownloadUrl: `${signed}?sig=signature-secret`}),
    request: async () => {
      attempts++;
      return new Response('response-body-secret', {status: 503, headers: {
        'x-ms-error-code': attempts === 1 ? 'ServerBusy' : 'https://secret.invalid/?sig=hidden',
        'x-ms-request-id': '12345678-abcd-1234-abcd-123456789abc',
        'retry-after': attempts === 1 ? '2' : 'header-secret',
        'authorization': 'Bearer token-secret',
        'location': 'https://secret.invalid/signed',
      }});
    },
  }), /HTTP_503/);
  assert.equal(attempts, 5);
  assert.equal(warnings.mock.calls.length, 5);
  assert.equal(info.mock.calls.length, 5);
  const entries = info.mock.calls.map(call =>
    JSON.parse(call.arguments[0].replace('Dependency cache HTTP evidence ', '')));
  assert.deepEqual(entries.map(entry => entry.attempt), [1, 2, 3, 4, 5]);
  assert.equal(entries[0].serviceErrorCode, 'ServerBusy');
  assert.equal(entries[0].retryAfterSeconds, '2');
  assert.equal(entries[1].serviceErrorCode, undefined);
  assert.equal(entries[1].retryAfterSeconds, undefined);
  for (const entry of entries) {
    assert.equal(entry.status, 503);
    assert.equal(entry.objectId, createHash('sha256').update('wanted').digest('hex'));
    assert.equal(entry.serviceRequestId, '12345678-abcd-1234-abcd-123456789abc');
    assert(Number.isFinite(Date.parse(entry.startedAt)));
    assert(entry.elapsedMs >= 0);
  }
  assert(!JSON.stringify(info.mock.calls).match(/signature-secret|response-body-secret|header-secret|token-secret|secret\.invalid|wanted/));
  await assert.rejects(fs.stat(path.join(dir, 'dest')), {code: 'ENOENT'});
});

test('retries an interrupted cache archive and verifies the replacement stream', async (t) => {
  const {dir, member, source} = await fixture(t);
  const destination = path.join(dir, 'restored');
  const data = await fs.readFile(source);
  let attempts = 0;
  await safeRestore([member], 'wanted', [], {
    destination,
    delay: async () => {},
    download: async () => ({ok: true, matchedKey: 'wanted', signedDownloadUrl: signed}),
    request: async () => new Response(++attempts === 1 ? data.subarray(0, 12) : data),
  });
  assert.equal(attempts, 2);
  assert.equal(await fs.readFile(destination, 'utf8'), 'ordinary public cache bytes');
});

test('backs off through transient archive outages and bounds Retry-After', async (t) => {
  const {dir, member, source} = await fixture(t);
  const delays = [];
  let attempts = 0;
  await safeRestore([member], 'wanted', [], {
    destination: path.join(dir, 'restored'),
    download: async () => ({ok: true, matchedKey: 'wanted', signedDownloadUrl: signed}),
    delay: async milliseconds => delays.push(milliseconds),
    request: async () => ++attempts < 5 ?
      new Response('unavailable', {status: 503, headers: {'Retry-After': attempts === 1 ? '120' : 'invalid'}}) :
      new Response(await fs.readFile(source)),
  });
  assert.equal(attempts, 5);
  assert.deepEqual(delays, [30_000, 2000, 4000, 8000]);
  assert.equal(await fs.readFile(path.join(dir, 'restored'), 'utf8'), 'ordinary public cache bytes');
});

test('persistent archive outages stop after five attempts', async (t) => {
  const {dir, member} = await fixture(t);
  let attempts = 0;
  const delays = [];
  await assert.rejects(safeRestore([member], 'wanted', [], {
    destination: path.join(dir, 'restored'),
    download: async () => ({ok: true, matchedKey: 'wanted', signedDownloadUrl: signed}),
    delay: async milliseconds => delays.push(milliseconds),
    request: async () => { attempts++; return new Response('unavailable', {status: 503}); },
  }), /HTTP_503/);
  assert.equal(attempts, 5);
  assert.deepEqual(delays, [1000, 2000, 4000, 8000]);
  await assert.rejects(fs.stat(path.join(dir, 'restored')), {code: 'ENOENT'});
});

test('temporary metadata DNS failures retry before restoring the verified archive', async (t) => {
  const {dir, member, source} = await fixture(t);
  let attempts = 0;
  const delays = [];
  const destination = path.join(dir, 'restored');
  await safeRestore([member], 'wanted', [], {
    destination,
    delay: async ms => delays.push(ms),
    download: async () => {
      if (++attempts < 3) throw Object.assign(new Error('unavailable'), {code: 'EAI_AGAIN'});
      return {ok: true, matchedKey: 'wanted', signedDownloadUrl: signed};
    },
    request: async () => new Response(await fs.readFile(source)),
  });
  assert.equal(attempts, 3);
  assert.deepEqual(delays, [1000, 2000]);
  assert.equal(await fs.readFile(destination, 'utf8'), 'ordinary public cache bytes');
});

test('metadata authentication failures are terminal and transient failures have a retry bound', async () => {
  for (const [code, limit] of [['HTTP_403', 1], ['HTTP_503', 5], ['EAI_AGAIN', 5], ['CACHE_DNS_FAILED', 1]]) {
    let attempts = 0;
    await assert.rejects(safeRestore(['member'], 'wanted', [], {
      delay: async () => {},
      download: async () => {
        attempts++;
        throw Object.assign(new Error('metadata failure'), {code});
      },
      request: () => assert.fail('Metadata did not resolve'),
    }), {code});
    assert.equal(attempts, limit);
  }
});

test('retries the untyped 429 returned by the GitHub toolkit RPC client', async () => {
  let attempts = 0;
  const delays = [];
  await safeRestore(['member'], 'wanted', [], {
    download: async () => {
      if (++attempts === 1) throw new Error('Failed to GetCacheEntryDownloadURL: Rate limited: Failed request: (429) Too Many Requests');
      return {ok: false};
    },
    delay: async ms => delays.push(ms),
  });
  assert.equal(attempts, 2);
  assert.equal(delays.length, 1);
  assert.ok(delays[0] >= 60_000 && delays[0] < 75_000);
});

test('retry throttled lookup when the repository cache quota resets', async () => {
  const delays = [];
  let attempts = 0;
  await safeRestore(['member'], 'wanted', [], {
    download: async () => {
      if (++attempts === 1) throw Object.assign(new Error('throttled'), {code: 'HTTP_429', retryAfterMs: 5000});
      return {ok: false};
    },
    delay: async ms => delays.push(ms),
  });
  assert.equal(delays.length, 1);
  assert.ok(delays[0] >= 5000 && delays[0] < 6000);
});

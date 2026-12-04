'use strict';

const {test} = require('node:test');
const assert = require('node:assert/strict');
const {createHash} = require('node:crypto');
const {mkdtemp, readFile, writeFile, rm, stat, open} = require('node:fs/promises');
const {Readable} = require('node:stream');
const {tmpdir} = require('node:os');
const path = require('node:path');
const http = require('node:http');
const {startProxy, fetchPublic, validateKey} = require('./proxy.cjs');

const manifestType = 'application/vnd.oci.image.manifest.v1+json';
test('CodeQL bundle route rejects content that differs from the published digest', async t => {
  const dir = await scratch(t);
  const calls = mockFetch(t, [new Response('corrupt CodeQL bundle')]);
  await assert.rejects(fetchPublic(
    '/raw/codeql/codeql-bundle-v2.27.2/codeql-bundle-linux64.tar.zst',
    path.join(dir, 'bundle.tar.zst'),
  ), /mismatch/i);
  assert.equal(calls[0].url.href,
    'https://github.com/github/codeql-action/releases/download/codeql-bundle-v2.27.2/codeql-bundle-linux64.tar.zst');
});
const hash = bytes => createHash('sha256').update(bytes).digest('hex');
async function scratch(t) {
  const dir = await mkdtemp(path.join(tmpdir(), 'artifact-proxy-'));
  t.after(() => rm(dir, {recursive: true, force: true}));
  return dir;
}
function mockFetch(t, responses) {
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    calls.push({url: new URL(url), headers: options.headers});
    assert.ok(responses.length, 'unexpected upstream call');
    return responses.shift();
  });
  return calls;
}
function get(base, key, method = 'GET', headers = {}) {
  const url = new URL(base);
  return new Promise((accept, reject) => {
    http.request({hostname: url.hostname, port: url.port, path: key, method, headers}, res => {
      const chunks = [];
      res.on('data', chunk => chunks.push(chunk));
      res.on('end', () => accept({status: res.statusCode, headers: res.headers, body: Buffer.concat(chunks)}));
      res.on('error', reject);
    }).on('error', reject).end();
  });
}

test('GraalPy wheel indexes, redirected wheels and versioned patches replay without origins', async t => {
  const dir = await scratch(t);
  const filename = 'pydantic_core-2.10.1-graalpy311-graalpy241_311_native-manylinux_2_28_x86_64.whl';
  const wheel = Buffer.from('verified wheel fixture');
  const wheelKey = `/graalpy/wheels/${filename}`;
  const metadataKey = '/graalpy/patches/25.0.3/metadata.toml';
  const patchKey = '/graalpy/patches/25.0.3/pydantic.patch';
  const calls = mockFetch(t, [
    new Response(`<html><a href="https://gds.oracle.com/download/graalpy-wheels/${filename}#sha256=${hash(wheel)}">wheel</a></html>`,
      {headers: {'content-type': 'text/html'}}),
    new Response(null, {status: 302, headers: {
      location: 'https://objectstorage.uk-london-1.oraclecloud.com/p/public-fixture/n/fixture/b/gds-artifacts/o/wheel',
    }}),
    new Response(wheel),
    new Response('[pydantic]\nrules = []\n'),
    new Response('patch fixture'),
  ]);
  const entries = new Map();
  const proxy = await startProxy({resolve: async key => {
    if (!entries.has(key)) {
      const file = path.join(dir, hash(key));
      entries.set(key, {...await fetchPublic(key, file), path: file});
    }
    return entries.get(key);
  }});
  t.after(proxy.close);
  const response = await get(proxy.url, '/graalpy/simple/pydantic-core/');
  assert.equal(response.status, 200);
  assert.equal(response.headers['content-type'], 'application/vnd.pypi.simple.v1+json');
  const index = JSON.parse(response.body);
  assert.deepEqual(index.files, [{filename, url: wheelKey, hashes: {sha256: hash(wheel)}}]);
  assert.equal(hash((await get(proxy.url, wheelKey)).body), hash(wheel));
  assert.equal((await get(proxy.url, metadataKey)).body.toString(), '[pydantic]\nrules = []\n');
  assert.equal((await get(proxy.url, patchKey)).body.toString(), 'patch fixture');
  assert.equal(calls[0].url.href, 'https://www.graalvm.org/python/wheels/pydantic-core/');
  assert.equal(calls[3].url.href,
    'https://raw.githubusercontent.com/oracle/graalpython/refs/heads/github/patches/25.0.3/graalpython/lib-graalpython/patches/metadata.toml');
  const replay = await startProxy({resolve: async key => entries.get(key)});
  t.after(replay.close);
  for (const key of ['/graalpy/simple/pydantic-core/', wheelKey, metadataKey, patchKey]) {
    assert.equal((await get(replay.url, key)).status, 200);
  }
  assert.equal(calls.length, 5);
});

test('GraalPy metadata rejects links outside the fixed public wheel path', async t => {
  const dir = await scratch(t);
  for (const href of [
    'https://attacker.invalid/download/graalpy-wheels/example.whl',
    'https://gds.oracle.com/other/example.whl',
    'https://user:password@gds.oracle.com/download/graalpy-wheels/example.whl',
    'http://gds.oracle.com/download/graalpy-wheels/example.whl',
    'https://gds.oracle.com/download/graalpy-wheels/example.whl?token=other',
  ]) {
    mockFetch(t, [new Response(`<a href="${href}">wheel</a>`)]);
    await assert.rejects(fetchPublic('/graalpy/simple/example', path.join(dir, hash(href))), /Unsupported GraalPy/);
  }
  for (const key of [
    '/graalpy/wheels/../../secret.whl', '/graalpy/patches/main/metadata.toml',
    '/graalpy/patches/25.0.3/../../secret.patch', '/graalpy/wheels/other.tar.gz',
  ]) assert.throws(() => validateKey(key));
});

test('closing the proxy waits for a disconnected request handler before closing its backend', async t => {
  let entered, release, disconnected;
  const started = new Promise(resolve => { entered = resolve; });
  const gate = new Promise(resolve => { release = resolve; });
  const peerClosed = new Promise(resolve => { disconnected = resolve; });
  let finished = false;
  const proxy = await startProxy({
    resolve: async () => undefined,
    async packageTransport(req, res) {
      res.once('close', disconnected);
      entered();
      await gate;
      finished = true;
      return true;
    },
  });
  let closing;
  t.after(async () => {
    release();
    await (closing || proxy.close());
  });
  const client = http.get(proxy.url + '/maven/example.jar');
  client.on('error', () => {});
  t.after(() => client.destroy());
  await started;
  let closed = false;
  closing = proxy.close().then(() => { closed = true; });
  client.destroy();
  await peerClosed;
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(closed, false);
  release();
  await closing;
  assert.equal(finished, true);
});

test('a client closing a verified response is reported separately from a cache failure', async t => {
  const dir = await scratch(t);
  const bytes = Buffer.alloc(8 * 1024 * 1024, 42);
  const file = path.join(dir, 'bytes');
  await writeFile(file, bytes);
  const previous = process.env.GITHUB_ACTIONS;
  process.env.GITHUB_ACTIONS = 'true';
  t.after(() => {
    if (previous === undefined) delete process.env.GITHUB_ACTIONS;
    else process.env.GITHUB_ACTIONS = previous;
  });
  const warnings = [], notices = [];
  t.mock.method(console, 'warn', line => warnings.push(String(line)));
  t.mock.method(console, 'info', line => notices.push(String(line)));
  const proxy = await startProxy({resolve: async () => ({
    path: file, type: 'application/octet-stream', size: bytes.length, digest: hash(bytes),
  })});
  t.after(proxy.close);
  const key = '/maven/example/demo/1.0/demo-1.0.jar';
  await new Promise((resolve, reject) => {
    http.get(proxy.url + key, res => {
      res.once('data', () => res.destroy());
      res.once('close', resolve);
    }).once('error', reject);
  });
  for (let i = 0; i < 100 && !notices.length && !warnings.length; i++) {
    await new Promise(resolve => setTimeout(resolve, 10));
  }
  assert.deepEqual(warnings, []);
  assert.equal(notices.length, 1);
  assert.match(notices[0], /^Dependency client disconnected /);
  const retry = await get(proxy.url, key);
  assert.equal(retry.status, 200);
  assert.equal(hash(retry.body), hash(bytes));
});

test('file errors and premature source closure remain cache failures', async t => {
  for (const code of ['EIO', undefined]) {
    await t.test(code || 'premature source close', async t => {
      const dir = await scratch(t);
      const file = path.join(dir, 'bytes');
      await writeFile(file, 'verified');
      const handle = await open(file, 'r');
      const prototype = Object.getPrototypeOf(handle);
      await handle.close();
      const previous = process.env.GITHUB_ACTIONS;
      process.env.GITHUB_ACTIONS = 'true';
      t.after(() => {
        if (previous === undefined) delete process.env.GITHUB_ACTIONS;
        else process.env.GITHUB_ACTIONS = previous;
      });
      const warnings = [], notices = [];
      t.mock.method(console, 'warn', line => warnings.push(String(line)));
      t.mock.method(console, 'info', line => notices.push(String(line)));
      t.mock.method(prototype, 'createReadStream', () => new Readable({
        read() { this.destroy(code ? Object.assign(new Error('read failed'), {code}) : undefined); },
      }));
      const proxy = await startProxy({resolve: async () => ({
        path: file, type: 'application/octet-stream', size: 8, digest: hash('verified'),
      })});
      t.after(proxy.close);
      await assert.rejects(get(proxy.url, '/maven/example/demo/1.0/demo-1.0.jar'));
      for (let i = 0; i < 100 && !warnings.length; i++) {
        await new Promise(resolve => setTimeout(resolve, 10));
      }
      assert.deepEqual(notices, []);
      assert.equal(warnings.length, 1);
      assert.match(warnings[0], /^Dependency request failed /);
      assert.match(warnings[0], new RegExp(`"code":"${code || 'ERR_STREAM_PREMATURE_CLOSE'}"`));
    });
  }
});

test('a client disconnecting during cache resolution never starts a response stream', async t => {
  const dir = await scratch(t);
  const file = path.join(dir, 'bytes');
  await writeFile(file, 'verified');
  const previous = process.env.GITHUB_ACTIONS;
  process.env.GITHUB_ACTIONS = 'true';
  t.after(() => {
    if (previous === undefined) delete process.env.GITHUB_ACTIONS;
    else process.env.GITHUB_ACTIONS = previous;
  });
  const warnings = [], notices = [];
  t.mock.method(console, 'warn', line => warnings.push(String(line)));
  t.mock.method(console, 'info', line => notices.push(String(line)));
  let release, started;
  const entered = new Promise(resolve => { started = resolve; });
  const pending = new Promise(resolve => { release = resolve; });
  const proxy = await startProxy({resolve: async () => {
    started();
    await pending;
    return {path: file, type: 'application/octet-stream', size: 8, digest: hash('verified')};
  }});
  t.after(proxy.close);
  const request = http.get(proxy.url + '/maven/example/demo/1.0/demo-1.0.jar');
  request.on('error', () => {});
  await entered;
  await new Promise(resolve => {
    request.once('close', resolve);
    request.destroy();
  });
  // Let the server observe the peer close while the cache operation is still pending.
  await new Promise(resolve => setTimeout(resolve, 25));
  release();
  for (let i = 0; i < 100 && !notices.length && !warnings.length; i++)
    await new Promise(resolve => setTimeout(resolve, 10));
  assert.deepEqual(warnings, []);
  assert.equal(notices.length, 1);
});

test('Terraform registry requests fetch metadata without downloading provider archives', async t => {
  const dir = await scratch(t);
  const calls = mockFetch(t, [new Response('{}'), new Response('{}')]);
  for (const resource of ['versions', '7.1.0/download/linux/amd64']) {
    await fetchPublic(`/terraform-registry/google-beta/${resource}`, path.join(dir, String(calls.length)));
    assert.equal(calls.at(-1).url.href, `https://registry.terraform.io/v1/providers/hashicorp/google-beta/${resource}`);
  }
  assert.throws(() => validateKey('/terraform-registry/unknown/versions'));
  assert.throws(() => validateKey('/terraform-registry/aws/token'));
});

test('Terraform provider downloads verify the archive checksum', async t => {
  const dir = await scratch(t);
  const calls = mockFetch(t, [new Response('archive'), new Response('wrong bytes')]);
  const key = `/terraform-provider/google-beta/7.1.0/linux_amd64/${hash('archive')}`;
  assert.equal((await fetchPublic(key, path.join(dir, 'good'))).digest, hash('archive'));
  assert.equal(calls[0].url.href,
    'https://releases.hashicorp.com/terraform-provider-google-beta/7.1.0/terraform-provider-google-beta_7.1.0_linux_amd64.zip');
  await assert.rejects(fetchPublic(key, path.join(dir, 'bad')), /digest|checksum/i);
});

test('native OCI, HEAD, conditional GET, ranges, and distinct offline miss', async t => {
  const dir = await scratch(t);
  const bytes = Buffer.from('{"schemaVersion":2}');
  const file = path.join(dir, 'bytes');
  const digest = hash(bytes);
  await writeFile(file, bytes);
  const keys = [];
  const proxy = await startProxy({resolve: async key => {
    keys.push(key);
    if (key.endsWith('/missing')) return null;
    if (key.endsWith('/offline')) throw Object.assign(new Error(), {code: 'CACHE_MISS'});
    return {path: file, type: manifestType, size: bytes.length, digest};
  }});
  t.after(proxy.close);
  const key = '/v2/dockerhub/library/test/manifests/v1';
  assert.equal((await get(proxy.url, '/v2/')).headers['docker-distribution-api-version'], 'registry/2.0');
  const head = await get(proxy.url, key, 'HEAD');
  assert.equal(head.status, 200);
  assert.equal(head.body.length, 0);
  assert.equal(head.headers['docker-content-digest'], `sha256:${digest}`);
  assert.equal(head.headers['content-length'], String(bytes.length));
  assert.equal((await get(proxy.url, key)).headers['content-type'], manifestType);
  assert.equal((await get(proxy.url, key, 'GET', {'if-none-match': head.headers.etag})).status, 304);
  const partial = await get(proxy.url, key, 'GET', {range: 'bytes=1-4'});
  assert.equal(partial.status, 206);
  assert.deepEqual(partial.body, bytes.subarray(1, 5));
  assert.equal(partial.headers['content-range'], `bytes 1-4/${bytes.length}`);
  assert.deepEqual((await get(proxy.url, key, 'GET', {range: 'bytes=-2'})).body, bytes.subarray(-2));
  assert.equal((await get(proxy.url, key, 'GET', {range: 'bytes=99-100'})).status, 416);
  assert.equal((await get(proxy.url, key + '/invalid')).status, 400);
  assert.equal((await get(proxy.url, key.replace('v1', 'missing'))).status, 404);
  const offline = await get(proxy.url, key.replace('v1', 'offline'));
  assert.equal(offline.status, 503);
  assert.equal(JSON.parse(offline.body).errors[0].message, `Missing published dependency ${key.replace('v1', 'offline')}`);
  assert.equal((await get(proxy.url, key.replace('v1', `sha256:${'a'.repeat(64)}`))).status, 502);
  const immutable = `/v2/dockerhub/library/test/blobs/sha256:${digest}`;
  assert.deepEqual((await get(proxy.url, immutable)).body, bytes);
  assert.deepEqual((await get(proxy.url, immutable, 'GET', {range: 'bytes=-3'})).body, bytes.subarray(-3));
  await writeFile(file, Buffer.alloc(bytes.length));
  assert.equal((await get(proxy.url, immutable)).status, 502);
  assert.equal((await get(proxy.url, key, 'PUT')).status, 405);
  const before = keys.length;
  for (const invalid of ['/raw/jdk/../x', '/maven/%2e%2e/x', '/maven/a%2fb', '/maven/a?token=1',
    '/raw/constructor/http', '/maven//tmp', '/maven/\\abc', '/v2/ghcr/example/blobs/sha256:invalid']) {
    assert.throws(() => validateKey(invalid));
    assert.equal((await get(proxy.url, invalid)).status, 400);
  }
  assert.equal(keys.length, before);
});

test('Maven falls back on a true Central 404 and caches exact uncompressed bytes', async t => {
  const dir = await scratch(t);
  const file = path.join(dir, 'artifact');
  const calls = mockFetch(t, [new Response('', {status: 404}), new Response('plugin', {headers: {'content-length': '6'}}),
    new Response('', {status: 404}), new Response('', {status: 404}), new Response('', {status: 429}),
    new Response('', {status: 429, headers: {'retry-after': '120'}}), new Response('', {status: 429}), new Response('', {status: 404}), new Response('', {status: 404})]);
  assert.deepEqual(await fetchPublic('/maven/org/example/plugin.jar', file),
    {type: 'text/plain', size: 6, digest: hash('plugin')});
  assert.equal((await readFile(file)).toString(), 'plugin');
  assert.deepEqual(calls.map(c => c.url.hostname), ['repo.maven.apache.org', 'plugins.gradle.org']);
  assert.equal(await fetchPublic('/maven/org/example/not-found.pom', path.join(dir, 'missing')), null);
  await assert.rejects(fetchPublic('/maven/org/example/error.pom', path.join(dir, 'error')), /429/);
  assert.equal(await fetchPublic('/maven/org/example/optional-marker.jar', path.join(dir, 'optional')), null);
  assert.deepEqual(calls.slice(-3).map(c => c.url.hostname),
    ['repo.maven.apache.org', 'maven-central.storage-download.googleapis.com', 'plugins.gradle.org']);
});

test('only optional benchmark offset tables treat upstream 403 as a missing object', async t => {
  const dir = await scratch(t);
  const calls = mockFetch(t, [
    ...Array.from({length: 4}, () => new Response(null, {status: 403})),
    new Response(null, {status: 404}),
    new Response('offsets'),
    ...Array.from({length: 3}, () => new Response(null, {status: 403})),
  ]);
  for (const corpus of ['geonames', 'http_logs', 'nested', 'nyc_taxis']) {
    assert.equal(await fetchPublic(`/benchmark/corpora/${corpus}/documents-1k.json.offset`,
      path.join(dir, corpus)), null);
  }
  const key = '/benchmark/corpora/geonames/documents-2-1k.json.offset';
  assert.equal(await fetchPublic(key, path.join(dir, 'missing')), null);
  assert.equal((await fetchPublic(key, path.join(dir, 'present'))).digest, hash('offsets'));
  for (const denied of [
    '/benchmark/corpora/geonames/documents-2-1k.json.bz2',
    '/benchmark/corpora/geonames/documents-2-1k.json',
    '/maven/org/example/denied.jar',
  ]) {
    await assert.rejects(fetchPublic(denied, path.join(dir, 'denied')), {status: 403});
  }
  assert.equal(calls.length, 9);
});

test('a throttled package download retries and records the successful response', async t => {
  const file = path.join(await scratch(t), 'package');
  const calls = mockFetch(t, [new Response(null, {status: 429}), new Response('artifact')]);
  assert.equal((await fetchPublic('/npm/example/-/example-1.0.0.tgz', file)).digest, hash('artifact'));
  assert.equal(calls.length, 2);
});

test('a Plugin Portal redirect to the same throttled Central metadata uses the confirmed mirror miss', async t => {
  const dir = await scratch(t);
  const calls = mockFetch(t, [new Response(null, {status: 429}), new Response(null, {status: 404}),
    new Response(null, {status: 303, headers: {location: 'https://repo.maven.apache.org/maven2/org/example/jib.module'}})]);
  assert.equal(await fetchPublic('/maven/org/example/jib.module', path.join(dir, 'missing')), null);
  assert.equal(calls.length, 3);
});

test('OCI authenticates anonymously only to registry realm and drops the token on CDN redirects', async t => {
  const dir = await scratch(t);
  const payload = 'blob';
  const digest = hash(payload);
  const challenge = 'Bearer realm="https://auth.docker.io/token",service="registry.docker.io",scope="repository:library/hello-world:pull"';
  const calls = mockFetch(t, [new Response(null, {status: 401, headers: {'www-authenticate': challenge}}),
    Response.json({token: 'public-scope'}), new Response(null, {status: 307, headers: {
      location: 'https://production.cloudflare.docker.com/blob?signature=sample'}}),
    new Response(payload, {headers: {'docker-content-digest': `sha256:${digest}`}})]);
  const result = await fetchPublic(`/v2/dockerhub/hello-world/blobs/sha256:${digest}`, path.join(dir, 'data'));
  assert.equal(result.digest, digest);
  assert.equal(calls[0].url.pathname, `/v2/library/hello-world/blobs/sha256:${digest}`);
  assert.equal(calls[1].url.searchParams.get('scope'), 'repository:library/hello-world:pull');
  assert.equal(calls[2].headers.authorization, 'Bearer public-scope');
  assert.equal(calls[3].headers.authorization, undefined);
});

test('Kubernetes blobs follow the exact Canada Central mirror with verified bytes', async t => {
  const dir = await scratch(t);
  const payload = 'public Kubernetes blob';
  const digest = hash(payload);
  const host = 'prod-registry-k8s-io-ca-central-1.s3.dualstack.ca-central-1.amazonaws.com';
  const calls = mockFetch(t, [
    new Response(null, {status: 307, headers: {location: `https://${host}/blob`}}),
    new Response(payload),
  ]);
  const result = await fetchPublic(`/v2/k8s/ingress-nginx/kube-webhook-certgen/blobs/sha256:${digest}`,
    path.join(dir, 'data'));
  assert.equal(result.digest, digest);
  assert.equal(await readFile(path.join(dir, 'data'), 'utf8'), payload);
  assert.equal(calls[0].url.hostname, 'registry.k8s.io');
  assert.equal(calls[1].url.hostname, host);
  assert.equal(calls[1].headers.authorization, undefined);
});

test('Kubernetes redirects reject Canada mirror look-alikes and unlisted S3 buckets', async t => {
  const dir = await scratch(t);
  const redirects = [
    'https://prod-registry-k8s-io-ca-central-1.s3.dualstack.ca-central-1.amazonaws.com.evil.test/blob',
    'https://unlisted.s3.dualstack.ca-central-1.amazonaws.com/blob',
    'https://prod-registry-k8s-io-ca-central-1.s3.dualstack.us-east-1.amazonaws.com/blob',
  ];
  const calls = mockFetch(t, redirects.map(location => new Response(null, {status: 307, headers: {location}})));
  for (const location of redirects) {
    await assert.rejects(fetchPublic(`/v2/k8s/ingress-nginx/kube-webhook-certgen/blobs/sha256:${hash('blob')}`,
      path.join(dir, 'data')), /Unapproved upstream redirect/, location);
  }
  assert.equal(calls.length, redirects.length);
});

test('rejects token realms, redirects, inconsistent sizes, bad media types and corrupt digests', async t => {
  const dir = await scratch(t);
  const file = path.join(dir, 'data');
  const digest = hash('original');
  const redirects = ['https://169.254.169.254/x', 'https://quay.io.evil.test/x', 'http://get.helm.sh/x',
    'https://user:password@get.helm.sh/x', 'https://get.helm.sh:8888/x'];
  const calls = mockFetch(t, [
    ...redirects.map(location => new Response(null, {status: 307, headers: {location}})),
    new Response(null, {status: 401, headers: {'www-authenticate': 'Bearer realm="https://example.test/token",service="ghcr.io"'}}),
    new Response('bad manifest', {headers: {'content-type': 'text/html'}}), new Response('altered'),
    new Response('size', {headers: {'content-length': '100'}}), new Response('unchanged'),
  ]);
  for (const _ of redirects) await assert.rejects(fetchPublic('/raw/helm/archive.tgz', file), /redirect/);
  await assert.rejects(fetchPublic('/v2/ghcr/org/repo/manifests/v1', file), /realm/);
  await assert.rejects(fetchPublic('/v2/ghcr/org/repo/manifests/v1', file), /headers/);
  await assert.rejects(fetchPublic(`/v2/ghcr/org/repo/blobs/sha256:${digest}`, file), /mismatch/);
  await assert.rejects(fetchPublic('/raw/helm/archive.tgz', file), /mismatch/);
  await assert.rejects(stat(file), {code: 'ENOENT'});
  await writeFile(file, 'keep');
  await assert.rejects(fetchPublic('/raw/jdk/archive.tgz', file), {code: 'EEXIST'});
  assert.equal(await readFile(file, 'utf8'), 'keep');
  assert.equal(calls.length, redirects.length + 5);
});

test('npm and Python metadata route package bytes locally and reject off-origin file URLs', async t => {
  const dir = await scratch(t);
  const tarball = 'https://registry.npmjs.org/@org/item/-/item-1.0.0.tgz';
  const wheel = 'https://files.pythonhosted.org/packages/ab/cd/idna-3.10-py3-none-any.whl';
  const responses = [Response.json({versions: {'1.0.0': {dist: {tarball}}}}),
    new Response('tgz'), Response.json({files: [{url: wheel, hashes: {sha256: hash('wheel')}}]},
      {headers: {'content-type': 'application/vnd.pypi.simple.v1+json'}}),
    new Response('wheel'), Response.json({versions: {'2': {dist: {tarball: 'https://unlisted.test/x'}}}})];
  const upstream = mockFetch(t, responses);
  const entries = new Map();
  const resolve = async key => {
    const file = path.join(dir, hash(key));
    if (!entries.has(key)) entries.set(key, {...await fetchPublic(key, file), path: file});
    return entries.get(key);
  };
  const proxy = await startProxy({resolve});
  t.after(proxy.close);
  const result = await get(proxy.url, '/npm/@org%2Fitem');
  const index = JSON.parse(result.body);
  assert.equal(index.versions['1.0.0'].dist.tarball, proxy.url + '/npm/@org/item/-/item-1.0.0.tgz');
  assert.equal((await get(proxy.url, new URL(index.versions['1.0.0'].dist.tarball).pathname)).body.toString(), 'tgz');
  const py = JSON.parse((await get(proxy.url, '/pypi/simple/idna/')).body);
  assert.equal(py.files[0].url, '/pypi/packages/ab/cd/idna-3.10-py3-none-any.whl');
  assert.equal((await get(proxy.url, py.files[0].url)).body.toString(), 'wheel');
  assert.equal((await get(proxy.url, '/npm/unknown')).status, 502);
  assert.equal(upstream.length, 5);
  assert.ok(entries.has('/npm/@org/item'));
  assert.ok(entries.has('/pypi/simple/idna'));
  const replay = await startProxy({resolve: async key => entries.get(key)});
  t.after(replay.close);
  assert.equal(JSON.parse((await get(replay.url, '/npm/@org/item')).body).versions['1.0.0'].dist.tarball,
    replay.url + '/npm/@org/item/-/item-1.0.0.tgz');
  for (const [authority, expected] of [['127.0.0.1:42801', 'http://127.0.0.1:42801'],
    ['127.0.0.1:99999', replay.url], ['unrelated.invalid', replay.url]]) {
    const response = await get(replay.url, '/npm/@org/item', 'GET', {host: authority});
    assert.equal(JSON.parse(response.body).versions['1.0.0'].dist.tarball, expected + '/npm/@org/item/-/item-1.0.0.tgz');
  }
});

test('a Gradle metadata probe reads only the published catalog', async t => {
  const key = '/maven/example/example.jar';
  const digest = hash('jar');
  const catalog = new Map([[key, {digest, type: 'application/java-archive', size: 3}]]);
  const proxy = await startProxy({catalog, resolve: () => assert.fail('restored payload'),
    packageTransport: () => assert.fail('started package service')});
  t.after(proxy.close);
  const head = await get(proxy.url, key, 'HEAD');
  assert.equal(head.status, 200);
  assert.equal(head.headers['content-length'], '3');
  assert.equal(head.headers.etag, `"${digest}"`);
  assert.equal((await get(proxy.url, key, 'GET', {'if-none-match': head.headers.etag})).status, 304);
});

test('origin report records upstream fallback without headers or query strings', async t => {
  const dir = await scratch(t);
  const report = path.join(dir, 'requests.jsonl');
  const previous = process.env.CI_DEPENDENCY_ORIGIN_REPORT;
  process.env.CI_DEPENDENCY_ORIGIN_REPORT = report;
  t.after(() => {
    if (previous === undefined) delete process.env.CI_DEPENDENCY_ORIGIN_REPORT;
    else process.env.CI_DEPENDENCY_ORIGIN_REPORT = previous;
  });
  const key = '/maven/example/plugin.pom';
  mockFetch(t, [new Response(null, {status: 404}), new Response('plugin')]);
  await fetchPublic(key, path.join(dir, 'plugin.pom'));
  const rows = (await readFile(report, 'utf8')).trim().split('\n').map(JSON.parse);
  assert.deepEqual(rows, [
    {key, host: 'repo.maven.apache.org', status: 404},
    {key, host: 'plugins.gradle.org', status: 200},
  ]);
});

test('OCI manifest and blob probes use catalog metadata and defer byte verification until GET', async t => {
  const digest = hash('oci');
  const manifest = '/v2/dockerhub/library/test/manifests/v1';
  const blob = `/v2/dockerhub/library/test/blobs/sha256:${digest}`;
  const wrong = blob.replace(digest, 'a'.repeat(64));
  const row = {digest, size: 3, type: manifestType};
  const observed = [];
  const proxy = await startProxy({catalog: new Map([[manifest, row], [blob, row], [wrong, row]]),
    observeMetadata: key => observed.push(key), resolve: () => assert.fail('restored payload')});
  t.after(proxy.close);
  for (const key of [manifest, blob]) {
    const head = await get(proxy.url, key, 'HEAD');
    assert.equal(head.status, 200);
    assert.equal(head.headers['docker-content-digest'], `sha256:${digest}`);
    assert.equal(head.headers['content-length'], '3');
    assert.equal((await get(proxy.url, key, 'GET', {'if-none-match': head.headers.etag})).status, 304);
  }
  assert.equal((await get(proxy.url, wrong, 'HEAD')).status, 502);
  assert.deepEqual(observed, [manifest, manifest, blob, blob]);
});

test('Go proxy advertises checksum support and fetches signed data from its database', async t => {
  const dir = await scratch(t);
  const proxy = await startProxy({resolve: () => assert.fail('fetched local capability marker')});
  t.after(proxy.close);
  assert.equal((await get(proxy.url, '/gomod/sumdb/sum.golang.org/supported')).status, 200);
  const keys = ['github.com/!burnt!sushi/toml/@v/v1.4.0.mod',
    'sumdb/sum.golang.org/lookup/github.com/!burnt!sushi/toml@v1.4.0', 'sumdb/sum.golang.org/tile/8/0/x001/002'];
  const calls = mockFetch(t, keys.map(() => new Response('data')));
  for (const [i, asset] of keys.entries()) {
    await fetchPublic(`/gomod/${asset}`, path.join(dir, String(i)));
    assert.equal(calls[i].url.href, asset.startsWith('sumdb/') ? `https://${asset.slice(6)}` : `https://proxy.golang.org/${asset}`);
  }
  for (const invalid of ['sumdb/elsewhere/supported', '../@v/base.mod', 'host:443/foo/@v/file.zip']) {
    assert.throws(() => validateKey(`/gomod/${invalid}`));
  }
});

test('benchmark corpus origin fills enforce the same pin used for cache freshness', async t => {
  const dir = await scratch(t);
  const key = '/benchmark/corpora/geonames/documents-2-1k.json.bz2';
  const calls = mockFetch(t, [new Response('corrupt corpus')]);
  const file = path.join(dir, 'corpus.bz2');
  await assert.rejects(fetchPublic(key, file), /Artifact digest or size mismatch/);
  assert.equal(calls[0].url.href,
    'https://opensearch-benchmark-workloads.s3.amazonaws.com/corpora/geonames/documents-2-1k.json.bz2');
  assert.equal(await stat(file).then(() => true, () => false), false);
});

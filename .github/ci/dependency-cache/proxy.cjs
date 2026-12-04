'use strict';

const http = require('node:http');
const {createHash} = require('node:crypto');
const {open, rm, readFile, appendFile} = require('node:fs/promises');
const {isAbsolute} = require('node:path');
const {Readable, Transform} = require('node:stream');
const {pipeline} = require('node:stream/promises');

const helmCharts = require('./helm-charts.json');

const terraformProviders = new Set(['aws', 'helm', 'google', 'google-beta', 'kubernetes', 'random']);
const digestPattern = /^[a-f0-9]{64}$/;
const manifestTypes = [
  'application/vnd.oci.image.index.v1+json', 'application/vnd.docker.distribution.manifest.list.v2+json',
  'application/vnd.oci.image.manifest.v1+json', 'application/vnd.docker.distribution.manifest.v2+json',
  'application/vnd.oci.artifact.manifest.v1+json',
];
const k8sCdn = /^[a-z][a-z0-9-]*-docker\.pkg\.dev$/;
const githubAssets = ['release-assets.githubusercontent.com', 'objects.githubusercontent.com'];
const registries = {
  dockerhub: {
    host: 'registry-1.docker.io', realm: 'https://auth.docker.io/token', service: 'registry.docker.io',
    cdn: ['production.cloudflare.docker.com', 'production.cloudfront.docker.com',
      'docker-images-prod.6aa30f8b08e16409b46e0173d6de2f56.r2.cloudflarestorage.com',
      /^docker-images-prod\.s3\.(dualstack\.)?[a-z0-9-]+\.amazonaws\.com$/],
  },
  'elastic-oci': {host: 'docker.elastic.co', realm: 'https://docker-auth.elastic.co/auth', service: 'token-service',
    repo: 'elasticsearch/elasticsearch-oss', cdn: ['docker-registry-production.d24a988e385e0074d717b6bdaea58f0d.r2.cloudflarestorage.com']},
  ghcr: {host: 'ghcr.io', realm: 'https://ghcr.io/token', service: 'ghcr.io', cdn: ['pkg-containers.githubusercontent.com']},
  quay: {host: 'quay.io', realm: 'https://quay.io/v2/auth', service: 'quay.io', cdn: [/^cdn[0-9]+\.quay\.io$/]},
  ecrpublic: {host: 'public.ecr.aws', realm: 'https://public.ecr.aws/token/', service: 'public.ecr.aws',
    cdn: [/^d[a-z0-9]+\.cloudfront\.net$/]},
  k8s: {host: 'registry.k8s.io', cdn: [k8sCdn,
    'prod-registry-k8s-io-ca-central-1.s3.dualstack.ca-central-1.amazonaws.com',
    'prod-registry-k8s-io-eu-central-1.s3.dualstack.eu-central-1.amazonaws.com',
    'prod-registry-k8s-io-us-east-1.s3.dualstack.us-east-1.amazonaws.com',
    'prod-registry-k8s-io-us-west-2.s3.dualstack.us-west-2.amazonaws.com']},
  mcr: {host: 'mcr.microsoft.com', cdn: [/^[a-z0-9-]+\.data\.mcr\.microsoft\.com$/]},
  gcr: {host: 'mirror.gcr.io', cdn: ['storage.googleapis.com']},
  distroless: {host: 'gcr.io', realm: 'https://gcr.io/v2/token', service: 'gcr.io', repo: 'distroless/static', cdn: []},
};
// Share content pins between origin integrity checks and cache freshness.
const pinnedRawArtifacts = {
  '/raw/codeql/codeql-bundle-v2.27.2/codeql-bundle-linux64.tar.zst': 'f24406b1557c506133db1f972758ee64f14eb3587a53367a1bd737f24495ea97',
  '/benchmark/corpora/geonames/documents-2-1k.json.bz2': 'aaca8054f73c5a536598fea2f192405d83164d13680259a23fc9242904041c8f',
  '/benchmark/corpora/http_logs/documents-181998-1k.json.bz2': '60f1e941a1a8b629c25b1f4dbe2cfc412f3096473d08289fcb893422b8c71eeb',
  '/benchmark/corpora/http_logs/documents-191998-1k.json.bz2': '4c0b804e0dff3609f5ea440e89140b5c8530bbb07822e8049802065e8a7f940c',
  '/benchmark/corpora/http_logs/documents-201998-1k.json.bz2': 'ab592f0b5acbc15c3063c869c7745b939d8ce27a6fb9a719476761a8f2dc09a1',
  '/benchmark/corpora/http_logs/documents-211998-1k.json.bz2': 'a9282264ba8efb3fe00926a5105748ff777dfef113815f7f1308affe544c93ac',
  '/benchmark/corpora/http_logs/documents-221998-1k.json.bz2': '38ce6c4dca1324f987f179baf963a4dd8f21badd23c4a8f7c8340a2833366044',
  '/benchmark/corpora/http_logs/documents-231998-1k.json.bz2': '6e5ca4d3d034898f6a904f2ebbaa05d79e1087fde8e51fab8fd4739cbfc2f1a2',
  '/benchmark/corpora/http_logs/documents-241998-1k.json.bz2': '1d67753ea0db5927edf98cefd084c42eccaa25914bde5593c60f21589d49bb36',
  '/benchmark/corpora/nested/documents-1k.json.bz2': 'fbd72015bbc2036488a4d3e3717356c056ce0ea40ae6a39f5baba6fd6995f3e1',
  '/benchmark/corpora/nyc_taxis/documents-1k.json.bz2': '58e9eec1da1b568609eaf962fc1abeb8fcf5ae1e61ef5988ec236a445ef76898',
  '/benchmark/workloads/fc64258a9b2ed2451423d7758ca1c5880626c520.tar.gz': '7127ec3aeb6123f44b87319f54d3a83c1e129bb35198095bac44580099f3bf40',
  '/k6-operator/3f43f7a5915587851f27063b8e28694a29a53f43': '87808985b4c5519b13673d1c1227250e6d215a710f04d5fe7c65c370105c7c0e',
  '/sample-cdk/5f3e2b7d7459f7435bd9a1539ff7360663dded6f.tar.gz': '22467ad1d1f341918dfb98f36704bc3738c8a87c818c7decda4e2a18945af2b8',
  '/raw/node/v22.14.0/node-v22.14.0-linux-arm64.tar.gz': '8cf30ff7250f9463b53c18f89c6c606dfda70378215b2c905d0a9a8b08bd45e0',
  '/raw/node/v22.14.0/node-v22.14.0-darwin-x64.tar.gz': '6698587713ab565a94a360e091df9f6d91c8fadda6d00f0cf6526e9b40bed250',
  '/raw/node/v22.14.0/node-v22.14.0-darwin-arm64.tar.gz': 'e9404633bc02a5162c5c573b1e2490f5fb44648345d64a958b17e325729a5e42',
  '/raw/node/v22.14.0/node-v22.14.0-linux-x64.tar.gz': '9d942932535988091034dc94cc5f42b6dc8784d6366df3a36c4c9ccb3996f0c2',
  '/raw/bubblewrap/bubblewrap_0.9.0-1ubuntu0.3_amd64.deb': '2461f1beee9cb04c8942739fe1a2b37e7b7c2a3d518f0779dc75f9245baa3094',
  '/raw/elastic/downloads/elasticsearch/elasticsearch-5.6.16.tar.gz': '6b035a59337d571ab70cea72cc55225c027ad142fbb07fd8984e54261657c77f',
  '/raw/elastic/downloads/elasticsearch/elasticsearch-6.8.23.tar.gz': '424af91f838f9e5f13e0292f97cbd6333535450291a621d761bd479dfc2dff78',
  '/raw/elastic/downloads/elasticsearch/elasticsearch-7.10.2-linux-x86_64.tar.gz': '3b7ae3b6f5f2248fa4441aa2cf653638c9022108f813e0081da13c378a35e11e',
  '/raw/elastic/downloads/elasticsearch-plugins/repository-azure/repository-azure-7.10.2.zip': 'c2196d93afd3b7a5e9da358ccaa9c912ffbec3d512c51ad14aecd0e5e428c1c7',
  '/raw/elastic/downloads/elasticsearch-plugins/repository-gcs/repository-gcs-5.6.16.zip': '0194c3f1f1fbd7b6e23df0ccd75f1d1ea2a7c078f9eddb18038cd8063de99843',
  '/raw/elastic/downloads/elasticsearch-plugins/repository-gcs/repository-gcs-6.8.23.zip': '7984d286ec016539947b5b15f968151a8525689debaf905056e64a0db501ca8a',
  '/raw/elastic/downloads/elasticsearch-plugins/repository-gcs/repository-gcs-7.10.2.zip': '25d5ade4bcd26ecd0c204b8b24813571e4e735e4d823926dd8dd178fb3813ba8',
  '/raw/elastic/downloads/elasticsearch-plugins/repository-azure/repository-azure-7.17.29.zip': '3a50c815590a4a3913a3a54f8b1dd67ff4b91be1e954726328b0a10129da90fd',
  '/raw/elastic/downloads/elasticsearch-plugins/repository-gcs/repository-gcs-7.17.29.zip': '4760c0e99c0073a73f7574169bccc9f870bea5990ff5fba6e1b5cd2930f13281',
  '/raw/elastic/downloads/elasticsearch/elasticsearch-7.17.29-linux-x86_64.tar.gz': 'f7175de3ac8ca16326b9dbdff4ef70bc3da6405efe624655444ba2464073ea8e',
  '/raw/elastic/downloads/elasticsearch/elasticsearch-8.17.10-linux-x86_64.tar.gz': '7f6317bc656c3d801e4e8cf478b924f219e523b40a2204859f378a6e76b340d0',
  '/raw/elastic/downloads/elasticsearch/elasticsearch-8.19.11-linux-x86_64.tar.gz': '9f78e28a97fdb163f0afde08681c21adf2fb252415d3024b7d42a943c5606ae4',
};
const rawOrigins = {
  codeql: ['https://github.com/github/codeql-action/releases/download/', githubAssets],
  'msk-iam': ['https://github.com/aws/aws-msk-iam-auth/releases/download/', githubAssets],
  stern: ['https://github.com/stern/stern/releases/download/', githubAssets],
  'mount-s3': ['https://mountpoint-s3-release.s3.amazonaws.com/', []],
  gcsfuse: ['https://github.com/GoogleCloudPlatform/gcsfuse/releases/download/', githubAssets],
  al2023: ['https://cdn.amazonlinux.com/al2023/', []],
  alpine: ['https://dl-cdn.alpinelinux.org/alpine/', []],
  'elastic-legacy': ['https://download.elastic.co/', []],
  bubblewrap: ['https://security.ubuntu.com/ubuntu/pool/main/b/bubblewrap/', []],
  jdk: ['https://download.java.net/', []],
  corretto: ['https://corretto.aws/downloads/', []],
  k3s: ['https://github.com/k3s-io/k3s/releases/download/', githubAssets],
  kind: ['https://github.com/kubernetes-sigs/kind/releases/download/', githubAssets],
  crane: ['https://github.com/google/go-containerregistry/releases/download/', githubAssets],
  argo: ['https://github.com/argoproj/argo-workflows/releases/download/', githubAssets],
  kubectl: ['https://dl.k8s.io/', ['cdn.dl.k8s.io']],
  helm: ['https://get.helm.sh/', []],
  gradle: ['https://services.gradle.org/distributions/', ['downloads.gradle.org', 'github.com', ...githubAssets]],
  temurin: ['https://github.com/adoptium/temurin21-binaries/releases/download/', githubAssets],
  opensearch: ['https://artifacts.opensearch.org/', []],
  elastic: ['https://artifacts.elastic.co/', []],
};
const mavenOrigins = ['https://repo.maven.apache.org/maven2/', 'https://plugins.gradle.org/m2/'];
const mavenCdn = ['plugins-artifacts.gradle.org', 'repo.maven.apache.org', 'repo1.maven.org'];

function canonicalKey(key) {
  if (typeof key === 'string' && key.startsWith('/gomod/')) return key.replace(/%21/gi, '!').replace(/%2b/gi, '+');
  // DNF appends the anonymous instance identifier to repo metadata requests.
  if (typeof key === 'string' && key.startsWith('/raw/al2023/') && key.endsWith('?instance_id=none')) {
    return key.slice(0, -'?instance_id=none'.length).replace(/%2b/gi, '+');
  }
  if (typeof key === 'string' && key.startsWith('/raw/al2023/blobstore/')) return key.replace(/%2b/gi, '+');
  if (typeof key === 'string' && /^\/npm\/@[a-z0-9._-]+%2f[a-z0-9._-]+$/i.test(key)) return key.replace(/%2f/i, '/');
  if (typeof key === 'string' && /^\/(?:pypi|graalpy)\/simple\/[a-z0-9._-]+\/$/i.test(key)) return key.slice(0, -1);
  return key;
}

function parseKey(key) {
  if (typeof key !== 'string' || key.length > 2048 || !key.startsWith('/')) throw new Error('Invalid artifact key');
  const parts = key.slice(1).split('/');
  if (parts[0] === 'gomod') {
    const segments = parts.slice(1);
    if (segments.some(part => !/^[a-zA-Z0-9._+@!-]+$/.test(part) || part === '.' || part === '..')) {
      throw new Error('Invalid Go module proxy path');
    }
    const artifact = segments.join('/');
    const moduleRequest = /^(?!sumdb\/).+\/(?:@latest|@v\/(?:list|[a-zA-Z0-9._+!-]+\.(?:zip|mod|info)))$/.test(artifact);
    const checksumRequest = /^sumdb\/sum\.golang\.org\/(?:supported|latest|lookup\/.+@[^/]+|tile\/[0-9]+\/.+)$/.test(artifact);
    if (!moduleRequest && !checksumRequest) throw new Error('Unsupported Go module proxy request');
    if (checksumRequest) return {urls: [new URL('./' + segments.slice(2).join('/'), 'https://sum.golang.org/')], cdn: []};
    return {urls: [new URL('./' + artifact, 'https://proxy.golang.org/')], cdn: ['storage.googleapis.com']};
  }
  if (parts.some(part => !/^[A-Za-z0-9._+@:-]+$/.test(part) || part === '.' || part === '..')) {
    throw new Error('Invalid artifact path');
  }
  const [kind, originId] = parts;
  if (key === '/k6-operator/3f43f7a5915587851f27063b8e28694a29a53f43') {
    return {urls: [new URL(`https://codeload.github.com/grafana/k6-operator/tar.gz/${originId}`)], cdn: [],
      digest: pinnedRawArtifacts[key]};
  }
  if (kind === 'terraform-registry') {
    const [, provider, ...suffix] = parts;
    const resource = suffix.join('/');
    if (!terraformProviders.has(provider) ||
        !(resource === 'versions' || /^\d+\.\d+\.\d+\/download\/linux\/amd64$/.test(resource))) {
      throw new Error('Unsupported Terraform registry request');
    }
    return {urls: [new URL(`https://registry.terraform.io/v1/providers/hashicorp/${provider}/${resource}`)], cdn: [],
      terraformIndex: resource === 'versions'};
  }
  if (kind === 'terraform-provider') {
    const [, provider, version, platform, digest] = parts;
    if (parts.length !== 5 || !terraformProviders.has(provider) ||
        !/^\d+\.\d+\.\d+$/.test(version) || platform !== 'linux_amd64' || !digestPattern.test(digest)) {
      throw new Error('Unsupported Terraform provider archive');
    }
    const name = `terraform-provider-${provider}`;
    const archive = `${name}_${version}_${platform}.zip`;
    return {urls: [new URL(`https://releases.hashicorp.com/${name}/${version}/${archive}`)], cdn: [], digest};
  }
  if (kind === 'npm') {
    const scoped = /^@[a-z0-9._-]+$/.test(parts[1]);
    const packageLength = scoped ? 3 : 2;
    if (!/^[a-z0-9][a-z0-9._-]*$/.test(parts[packageLength - 1] || '')) throw new Error('Invalid npm package');
    const metadata = parts.length === packageLength;
    const tarball = parts.length === packageLength + 2 && parts[packageLength] === '-' &&
      /^[A-Za-z0-9._+-]+\.tgz$/.test(parts.at(-1));
    if (!(metadata || tarball)) throw new Error('Invalid npm path');
    return {urls: [new URL('./' + parts.slice(1).join('/'), 'https://registry.npmjs.org/')], cdn: [], npmMetadata: metadata};
  }
  if (kind === 'pypi' && originId === 'simple' && parts.length === 3 && /^[a-z0-9][a-z0-9._-]*$/i.test(parts[2])) {
    return {urls: [new URL(`https://pypi.org/simple/${parts[2]}/`)], cdn: [], pypiMetadata: true};
  }
  if (kind === 'pypi' && originId === 'packages' && parts.length >= 4) {
    return {urls: [new URL('./' + parts.slice(1).join('/'), 'https://files.pythonhosted.org/')], cdn: []};
  }
  if (kind === 'graalpy' && originId === 'simple' && parts.length === 3 && /^[a-z0-9][a-z0-9._-]*$/i.test(parts[2])) {
    return {urls: [new URL(`https://www.graalvm.org/python/wheels/${parts[2]}/`)], cdn: [], graalpyMetadata: true};
  }
  if (kind === 'graalpy' && originId === 'wheels' && parts.length === 3 && /^[A-Za-z0-9._+-]+\.whl$/.test(parts[2])) {
    return {urls: [new URL(`https://gds.oracle.com/download/graalpy-wheels/${parts[2]}`)],
      cdn: ['objectstorage.uk-london-1.oraclecloud.com']};
  }
  if (kind === 'graalpy' && originId === 'patches' && parts.length === 4 &&
      /^\d+\.\d+\.\d+$/.test(parts[2]) && /^(?:metadata\.toml|[A-Za-z0-9._+-]+\.patch)$/.test(parts[3])) {
    return {urls: [new URL(`https://raw.githubusercontent.com/oracle/graalpython/refs/heads/github/patches/${parts[2]}/graalpython/lib-graalpython/patches/${parts[3]}`)],
      cdn: [], graalpyPatchIndex: parts[3] === 'metadata.toml'};
  }
  if (key === '/maven/com/floragunn/search-guard-suite-plugin/7.10.2-53.5.0/search-guard-suite-plugin-7.10.2-53.5.0.zip') {
    return {urls: [new URL(key.slice('/maven/'.length), 'https://maven.search-guard.com/search-guard-suite-release/')], cdn: []};
  }
  if (kind === 'maven' && parts.length >= 2) {
    return {urls: mavenOrigins.map(origin => new URL('./' + parts.slice(1).join('/'), origin)), cdn: mavenCdn};
  }
  if (kind === 'helm' && parts.length === 3 && Object.hasOwn(helmCharts, originId)) {
    const chart = helmCharts[originId];
    if (parts[2] !== `${originId}-${chart.version}.tgz`) throw new Error('Unpinned Helm chart');
    const url = new URL(chart.url);
    return {urls: [url], cdn: url.hostname === 'github.com' ? githubAssets : [], digest: chart.digest};
  }
  if (kind === 'migration-release' && parts.length === 3 && /^\d+\.\d+\.\d+$/.test(originId) &&
      ['aws-bootstrap.sh', `migration-assistant-${originId}.tgz`, 'Migration-Assistant-Infra-Create-VPC-eks.template.json',
        'Migration-Assistant-Infra-Import-VPC-eks.template.json'].includes(parts[2])) {
    return {urls: [new URL(`https://github.com/opensearch-project/opensearch-migrations/releases/download/${originId}/${parts[2]}`)], cdn: githubAssets};
  }
  if (key === '/sample-cdk/5f3e2b7d7459f7435bd9a1539ff7360663dded6f.tar.gz') {
    return {urls: [new URL('https://codeload.github.com/aws-samples/amazon-opensearch-service-sample-cdk/tar.gz/5f3e2b7d7459f7435bd9a1539ff7360663dded6f')], cdn: [], digest: pinnedRawArtifacts[key]};
  }
  if (key === '/benchmark/workloads/fc64258a9b2ed2451423d7758ca1c5880626c520.tar.gz') {
    return {urls:[new URL('https://codeload.github.com/opensearch-project/opensearch-benchmark-workloads/tar.gz/fc64258a9b2ed2451423d7758ca1c5880626c520')], cdn:[], digest:pinnedRawArtifacts[key]};
  }
  if (/^\/benchmark\/corpora\/(geonames|http_logs|nested|nyc_taxis)\/[\w.-]+-1k(?:\.[\w.-]+)?$/.test(key)) {
    return {urls:[new URL(key.slice('/benchmark'.length), 'https://opensearch-benchmark-workloads.s3.amazonaws.com')], cdn:[],
      digest: pinnedRawArtifacts[key], optionalOffset: key.endsWith('.json.offset')};
  }
  if (kind === 'console-editor') {
    const sources = {
      'plug.vim': 'https://raw.githubusercontent.com/junegunn/vim-plug/4c4e56b5f7384369927a075804b6a17de7644edd/plug.vim',
      'coc.nvim.tar.gz': 'https://codeload.github.com/neoclide/coc.nvim/tar.gz/f3f05e1074c4dca8f3244684186bbf8687952ad0',
      'vim-commentary.tar.gz': 'https://codeload.github.com/tpope/vim-commentary/tar.gz/64a654ef4a20db1727938338310209b6a63f60c9',
    };
    if (parts.length !== 2 || !Object.hasOwn(sources, originId)) throw new Error('Unknown migration console editor asset');
    return {urls: [new URL(sources[originId])], cdn: []};
  }
  if (kind === 'raw' && originId === 'node') {
    const digest = pinnedRawArtifacts[key];
    if (parts.length !== 4 || parts[2] !== 'v22.14.0' || !digest) throw new Error('Unpinned Node.js distribution');
    return {urls: [new URL(`https://nodejs.org/dist/${parts[2]}/${parts[3]}`)], cdn: [], digest};
  }
  if (kind === 'raw' && Object.hasOwn(rawOrigins, originId) && parts.length >= 3) {
    const [origin, cdn] = rawOrigins[originId];
    const asset = parts.slice(2).join('/');
    const upstreamPath = originId === 'al2023' ? asset.replaceAll('+', '%2B') : asset;
    return {urls: [new URL('./' + upstreamPath, origin)], cdn, digest: pinnedRawArtifacts[key]};
  }
  if (kind !== 'v2' || !Object.hasOwn(registries, originId) || parts.length < 5) throw new Error('Unsupported artifact route');
  const operation = parts.at(-2);
  const ref = parts.at(-1);
  const repos = parts.slice(2, -2);
  if (repos.some(part => !/^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*$/.test(part))) throw new Error('Invalid OCI repository');
  const digest = /^sha256:([a-f0-9]{64})$/.exec(ref)?.[1];
  if (!((operation === 'blobs' && digest) ||
        (operation === 'manifests' && (digest || /^[\w][\w.-]{0,127}$/.test(ref))))) throw new Error('Invalid OCI reference');
  const registry = registries[originId];
  if (originId === 'dockerhub' && repos.length === 1) repos.unshift('library');
  const repo = repos.join('/');
  if (registry.repo && registry.repo !== repo) throw new Error('Unsupported public OCI repository');
  return {urls: [new URL(`https://${registry.host}/v2/${repo}/${operation}/${ref}`)], cdn: registry.cdn, registry,
    repo, digest, manifest: operation === 'manifests', oci: true};
}

function validateKey(key) {
  parseKey(key);
  return key;
}

function allowed(url, hosts) {
  return url.protocol === 'https:' && !url.username && !url.password && !url.port &&
    hosts.some(host => typeof host === 'string' ? host === url.hostname : host.test(url.hostname));
}

async function request(key, url, cdn, headers = {}, knownMissingUrl) {
  const hosts = [url.hostname, ...cdn];
  let current = url;
  for (let count = 0; count <= 5; count++) {
    if (!allowed(current, hosts)) throw new Error('Unapproved upstream redirect');
    // The Plugin Portal redirects optional metadata back to the same Central URL.
    if (current.href === knownMissingUrl) return new Response(null, {status: 404});
    const outgoing = {...headers, 'accept-encoding': 'identity'};
    if (current.origin !== url.origin) delete outgoing.authorization;
    let response;
    try {
      response = await fetch(current, {headers: outgoing, redirect: 'manual', signal: AbortSignal.timeout(600_000)});
    } finally {
      const report = process.env.CI_DEPENDENCY_ORIGIN_REPORT;
      if (report) {
        const event = {key, host: current.hostname, status: response?.status ?? 'error'};
        const line = JSON.stringify(event);
        if (process.env.CODEBUILD_BUILD_ID) console.log(`Dependency origin request ${line}`);
        await appendFile(report, line + '\n', {mode: 0o600});
      }
    }
    if (![301, 302, 303, 307, 308].includes(response.status)) return response;
    const location = response.headers.get('location');
    await response.body?.cancel();
    if (!location) throw new Error('Upstream redirect has no location');
    current = new URL(location, current);
  }
  throw new Error('Too many upstream redirects');
}

async function anonymousToken(key, route, challenge) {
  if (!/^Bearer /i.test(challenge || '')) throw new Error('Unsupported registry authentication');
  const fields = Object.fromEntries([...challenge.matchAll(/([A-Za-z]+)="([^"]*)"/g)].map(match => match.slice(1)));
  const {registry, repo} = route;
  if (!registry.realm || fields.realm !== registry.realm || fields.service !== registry.service) {
    throw new Error('Unexpected public registry authentication realm');
  }
  const scope = registry.host === 'public.ecr.aws' ? 'aws' : `repository:${repo}:pull`;
  if (fields.scope && fields.scope !== scope) throw new Error('Unexpected public registry token scope');
  const url = new URL(registry.realm);
  url.searchParams.set('service', registry.service);
  url.searchParams.set('scope', scope);
  const response = await request(key, url, []);
  if (!response.ok) {
    await response.body?.cancel();
    throw new Error(`Public registry token request returned ${response.status}`);
  }
  let body = '';
  for await (const chunk of response.body) {
    body += Buffer.from(chunk).toString();
    if (body.length > 65536) throw new Error('Oversized registry token response');
  }
  const data = JSON.parse(body);
  const token = data.token || data.access_token;
  if (typeof token !== 'string' || !/^[\x21-\x7e]+$/.test(token)) throw new Error('Invalid public registry token');
  return token;
}

async function packageIndex(route, response) {
  const chunks = [];
  let size = 0;
  for await (const chunk of response.body) {
    size += chunk.length;
    if (size > 32 * 1024 * 1024) throw new Error('Package index exceeds the supported size');
    chunks.push(chunk);
  }
  const length = response.headers.get('content-length');
  if (length !== null && BigInt(length) !== BigInt(size)) throw new Error('Package index size mismatch');
  const text = Buffer.concat(chunks).toString('utf8');
  if (route.graalpyMetadata) {
    // The upstream wheel index is static HTML, not a PEP 691 JSON endpoint.
    // Accept only its simple href-only anchors, and map downloads to one fixed origin.
    const files = [];
    for (const [, attributes] of text.matchAll(/<a\b([^>]*)>/gi)) {
      const match = /^\s+href=(["'])([^"'<> \t\r\n]+)\1\s*$/.exec(attributes);
      if (!match) throw new Error('Unsupported GraalPy wheel index link');
      const url = new URL(match[2], route.urls[0]);
      if (!allowed(url, ['gds.oracle.com']) || url.search ||
          !/^\/download\/graalpy-wheels\/[A-Za-z0-9._+-]+\.whl$/.test(url.pathname) ||
          (url.hash && !/^#sha256=[a-f0-9]{64}$/.test(url.hash))) {
        throw new Error('Unsupported GraalPy wheel download URL');
      }
      const filename = url.pathname.split('/').at(-1);
      files.push({filename, url: `/graalpy/wheels/${filename}`,
        hashes: url.hash ? {sha256: url.hash.slice('#sha256='.length)} : {}});
    }
    return Buffer.from(JSON.stringify({meta: {'api-version': '1.0'}, files}));
  }
  const data = JSON.parse(text);
  function localFile(link, origin, prefix) {
    const url = new URL(link);
    if (!allowed(url, [origin]) || url.search || url.hash) throw new Error('Unsupported package download URL');
    const key = prefix + url.pathname;
    validateKey(key);
    return key;
  }
  if (route.npmMetadata) {
    for (const version of Object.values(data.versions || {})) {
      if (version.dist?.tarball) version.dist.tarball = localFile(version.dist.tarball, 'registry.npmjs.org', '/npm');
    }
  } else {
    if (!Array.isArray(data.files)) throw new Error('Invalid Python simple index');
    for (const file of data.files) file.url = localFile(file.url, 'files.pythonhosted.org', '/pypi');
  }
  return Buffer.from(JSON.stringify(data));
}

async function fetchPublic(key, destination, options) {
  for (let attempt = 0; ; attempt++) {
    try {
      return await fetchPublicOnce(key, destination, options);
    } catch (error) {
      if (error.status !== 429 || attempt >= 3) throw error;
      const seconds = /^\d+$/.test(error.retryAfter) ? Number(error.retryAfter) : NaN;
      const requested = Number.isNaN(seconds) ? Date.parse(error.retryAfter) - Date.now() : seconds * 1000;
      const delay = Math.max(1000 * 2 ** attempt + Math.random() * 500, requested || 0);
      if (delay > 60_000) throw error;
      await new Promise(resolve => setTimeout(resolve, delay));
    }
  }
}

async function fetchPublicOnce(key, destination, {maxBytes = Infinity} = {}) {
  const route = parseKey(key);
  const headers = {};
  if (route.manifest) headers.accept = manifestTypes.join(', ');
  if (route.npmMetadata) headers.accept = 'application/vnd.npm.install-v1+json';
  if (route.pypiMetadata) headers.accept = 'application/vnd.pypi.simple.v1+json';
  let knownMissingUrl;
  for (const url of route.urls) {
    let response = await request(key, url, route.cdn, headers, knownMissingUrl);
    // Query the independently hosted Central mirror when Central throttles this shared runner IP.
    // A mirror miss still falls through to the Gradle Plugin Portal for plugin-only artifacts.
    if (url.hostname === 'repo.maven.apache.org' && [429, 502, 503, 504].includes(response.status)) {
      await response.body?.cancel();
      const mirror = new URL(url.pathname, 'https://maven-central.storage-download.googleapis.com');
      response = await request(key, mirror, [], headers);
    }
    if (response.status === 401 && route.registry) {
      const challenge = response.headers.get('www-authenticate');
      await response.body?.cancel();
      const token = await anonymousToken(key, route, challenge);
      response = await request(key, url, route.cdn, {...headers, authorization: `Bearer ${token}`});
    }
    // Benchmark 2.3 generates offset tables locally when their optional download returns 403 or 404.
    // Keep access failures fatal for the corpus itself and every other dependency route.
    if (response.status === 404 || (response.status === 403 && route.optionalOffset)) {
      if (url.hostname === 'repo.maven.apache.org') knownMissingUrl = url.href;
      await response.body?.cancel();
      continue;
    }
    if (response.status !== 200 || !response.body) {
      await response.body?.cancel();
      throw Object.assign(new Error(`Artifact upstream returned ${response.status} for ${key}`), {
        status: response.status, retryAfter: response.headers.get('retry-after'),
      });
    }
    const type = route.graalpyMetadata ? 'application/vnd.pypi.simple.v1+json' :
      response.headers.get('content-type')?.split(';')[0].trim() || 'application/octet-stream';
    const announced = response.headers.get('docker-content-digest');
    const length = response.headers.get('content-length');
    if ((route.manifest && !manifestTypes.includes(type)) || (announced && !/^sha256:[a-f0-9]{64}$/.test(announced)) ||
        (response.headers.get('content-encoding') || 'identity').toLowerCase() !== 'identity' ||
        (length !== null && !/^\d+$/.test(length))) {
      await response.body.cancel();
      throw new Error('Invalid upstream artifact headers');
    }
    const hash = createHash('sha256');
    let size = 0;
    const meter = new Transform({transform(chunk, encoding, callback) {
      size += chunk.length;
      if (size > maxBytes) { callback(new Error('Cold dependency exceeds the job download limit')); return; }
      hash.update(chunk);
      callback(null, chunk);
    }});
    if (Number.isFinite(maxBytes) && length !== null && BigInt(length) > BigInt(maxBytes)) {
      await response.body.cancel();
      throw new Error('Cold dependency exceeds the job download limit');
    }
    // The recorder supplies a fresh temporary path. Do not truncate a pre-existing object.
    let file;
    try {
      file = await open(destination, 'wx', 0o600);
      const index = route.npmMetadata || route.pypiMetadata || route.graalpyMetadata;
      const input = index ? Readable.from([await packageIndex(route, response)]) : Readable.fromWeb(response.body);
      await pipeline(input, meter, file.createWriteStream());
      const digest = hash.digest('hex');
      if ((!index && length !== null && BigInt(length) !== BigInt(size)) || (route.digest && route.digest !== digest) ||
          (announced && announced !== `sha256:${digest}`)) throw new Error('Artifact digest or size mismatch');
      return {type, size, digest};
    } catch (error) {
      await response.body?.cancel().catch(() => {});
      if (file) {
        await file.close();
        await rm(destination, {force: true});
      }
      throw error;
    }
  }
  return null;
}

function rangeOf(header, size) {
  const match = /^bytes=(\d*)-(\d*)$/.exec(header);
  if (!match || (!match[1] && !match[2]) || !size) return null;
  const start = match[1] ? Number(match[1]) : Math.max(size - Number(match[2]), 0);
  const end = match[1] && match[2] ? Math.min(Number(match[2]), size - 1) : size - 1;
  return start >= 0 && start < size && end >= start ? {start, end} : null;
}

function errorResponse(res, status, code, message) {
  if (res.headersSent || res.destroyed) { res.destroy(); return; }
  const body = JSON.stringify({errors: [{code, message}]});
  res.writeHead(status, {'content-type': 'application/json', 'content-length': Buffer.byteLength(body)});
  res.end(body);
}

async function startProxy({host = '127.0.0.1', port = 0, resolve, catalog, observeMetadata, packageTransport, buildCache, buildkitCache}) {
  if (typeof resolve !== 'function') throw new Error('An artifact resolver is required');
  // A resolver may return a restored file. Check digest-addressed OCI content before serving even a range.
  const verified = new Map();
  const pending = new Set();
  async function handle(req, res) {
    let resource, stage;
    try {
      if (buildkitCache && req.url.startsWith('/v2/buildkit-cache/') && await buildkitCache(req,res)) return;
      if (buildCache && req.url.startsWith('/gradle-build-cache/') && await buildCache.handle(req,res)) return;
      if (!['GET', 'HEAD'].includes(req.method)) {
        res.setHeader('allow', 'GET, HEAD');
        return errorResponse(res, 405, 'UNSUPPORTED', 'Read-only artifact proxy');
      }
      const key = canonicalKey(req.url);
      if (key.startsWith('/v2/')) res.setHeader('docker-distribution-api-version', 'registry/2.0');
      if (key === '/gomod/sumdb/sum.golang.org/supported') {
        res.writeHead(200, {'content-length': 0});
        res.end();
        return;
      }
      if (key === '/v2/') {
        res.writeHead(200, {'content-type': 'application/json', 'content-length': 2});
        res.end('{}');
        return;
      }
      let route;
      try { route = parseKey(key); } catch { return errorResponse(res, 400, 'NAME_INVALID', 'Invalid artifact path'); }
      resource = key;
      stage = 'catalog';
      // npm package indexes are rewritten for the client. Their wire length and ETag depend on its authority.
      const metadata = catalog?.get(key);
      if (metadata && !metadata.missing && !route.npmMetadata && !req.headers.range) {
        const etag = `"${metadata.digest}"`;
        const unchanged = req.headers['if-none-match']?.split(',').some(value => ['*', etag, 'W/' + etag].includes(value.trim()));
        if (req.method === 'HEAD' || unchanged) {
          if (!digestPattern.test(metadata.digest) || !Number.isSafeInteger(metadata.size) || metadata.size < 0 ||
              (route.digest && route.digest !== metadata.digest) || (route.manifest && !manifestTypes.includes(metadata.type))) {
            throw new Error('Invalid catalog metadata');
          }
          observeMetadata?.(key, metadata.digest);
          if (route.oci) res.setHeader('docker-content-digest', `sha256:${metadata.digest}`);
          res.setHeader('etag', etag);
          res.setHeader('content-type', metadata.type);
          res.setHeader('content-length', metadata.size);
          res.setHeader('accept-ranges', 'bytes');
          res.writeHead(unchanged ? 304 : 200);
          res.end();
          return;
        }
      }
      stage = 'package-service';
      if (packageTransport && await packageTransport(req, res, key)) return;
      stage = 'resolve';
      const item = await resolve(key);
      stage = 'serve';
      if (!item) return errorResponse(res, 404, route.manifest ? 'MANIFEST_UNKNOWN' : 'BLOB_UNKNOWN', 'Artifact not found');
      if (!isAbsolute(item.path) || !digestPattern.test(item.digest) || !Number.isSafeInteger(item.size) || item.size < 0 ||
          (route.digest && item.digest !== route.digest) || (route.manifest && !manifestTypes.includes(item.type))) {
        throw new Error('Invalid artifact metadata');
      }
      const file = await open(item.path, 'r');
      try {
        const stat = await file.stat({bigint: true});
        if (!stat.isFile() || stat.size !== BigInt(item.size)) throw new Error('Invalid stored artifact size');
        // npm expects absolute dist.tarball URLs. The recorder stores portable paths so that a PR can
        // replay the same catalog on another ephemeral port. ETags/ranges below cover the response bytes.
        let payload, size = item.size, digest = item.digest;
        if (route.npmMetadata) {
          if (size > 32 * 1024 * 1024) throw new Error('Invalid npm index size');
          const metadata = JSON.parse(await readFile(file, 'utf8'));
          // The offline sandbox has a separate loopback port and forwards that authority through its Unix socket.
          const authority = /^(?:127\.0\.0\.1|localhost|\[::1\]):([1-9]\d{0,4})$/.exec(req.headers.host);
          const destination = authority && Number(authority[1]) <= 65535 ? req.headers.host :
            `${host.includes(':') ? `[${host}]` : host}:${server.address().port}`;
          for (const version of Object.values(metadata.versions || {})) {
            if (version.dist?.tarball) {
              const tarball = version.dist.tarball;
              if (!tarball.startsWith('/npm/')) throw new Error('Invalid stored npm package link');
              validateKey(tarball);
              version.dist.tarball = `http://${destination}${tarball}`;
            }
          }
          payload = Buffer.from(JSON.stringify(metadata));
          size = payload.length;
          digest = createHash('sha256').update(payload).digest('hex');
        }
        if (route.digest) {
          const identity = `${stat.dev}:${stat.ino}:${stat.size}:${stat.ctimeNs}:${route.digest}`;
          if (verified.get(item.path) !== identity) {
            const hash = createHash('sha256');
            for await (const chunk of file.createReadStream({start: 0, autoClose: false})) hash.update(chunk);
            if (hash.digest('hex') !== route.digest) throw new Error('Stored OCI bytes disagree with their requested digest');
            verified.set(item.path, identity);
          }
        }
        // Resolution and file verification can outlive the requesting client.
        // Its close event has already fired, so the pipeline listeners below
        // cannot identify that cancellation after the fact.
        if (res.destroyed) {
          if (process.env.GITHUB_ACTIONS === 'true' || process.env.CODEBUILD_BUILD_ID)
            console.info(`Dependency client disconnected ${JSON.stringify({key: resource, stage})}`);
          return;
        }
        const etag = `"${digest}"`;
        res.setHeader('etag', etag);
        res.setHeader('accept-ranges', 'bytes');
        res.setHeader('content-type', item.type);
        if (route.oci) res.setHeader('docker-content-digest', `sha256:${item.digest}`);
        if (req.headers['if-none-match']?.split(',').some(value => ['*', etag, 'W/' + etag].includes(value.trim()))) {
          res.writeHead(304);
          res.end();
          return;
        }
        let range;
        if (req.headers.range && (!req.headers['if-range'] || req.headers['if-range'] === etag)) {
          range = rangeOf(req.headers.range, size);
          if (!range) {
            res.setHeader('content-range', `bytes */${size}`);
            return errorResponse(res, 416, 'RANGE_INVALID', 'Invalid byte range');
          }
          res.setHeader('content-range', `bytes ${range.start}-${range.end}/${size}`);
        }
        res.setHeader('content-length', range ? range.end - range.start + 1 : size);
        res.writeHead(range ? 206 : 200);
        if (req.method === 'HEAD' || !size) { res.end(); return; }
        if (payload) { res.end(range ? payload.subarray(range.start, range.end + 1) : payload); return; }
        const source = file.createReadStream({start: 0, ...range, autoClose: false});
        let sourceFailed = false;
        let peerClosed = false;
        const sourceError = error => {
          // pipeline propagates a destination close back into the source.
          if (error.code !== 'ERR_STREAM_PREMATURE_CLOSE' || !res.destroyed) sourceFailed = true;
        };
        const sourceClose = () => {
          if (!source.readableEnded && !res.destroyed) sourceFailed = true;
        };
        const responseClose = () => {
          if (!res.writableFinished && !sourceFailed) peerClosed = true;
        };
        source.once('error', sourceError);
        source.once('close', sourceClose);
        res.once('close', responseClose);
        try {
          await pipeline(source, res);
        } catch (error) {
          if (error.code !== 'ERR_STREAM_PREMATURE_CLOSE' || !peerClosed || sourceFailed) throw error;
          // The response closed before the file stream failed. Keep this visible,
          // but do not claim we sent a 502 to a client that already disconnected.
          if (process.env.GITHUB_ACTIONS === 'true' || process.env.CODEBUILD_BUILD_ID) {
            console.info(`Dependency client disconnected ${JSON.stringify({key: resource, stage})}`);
          }
        } finally {
          source.off('error', sourceError);
          source.off('close', sourceClose);
          res.off('close', responseClose);
        }
      } finally {
        await file.close();
      }
    } catch (error) {
      const missing = error.code === 'CACHE_MISS';
      if (resource && (process.env.GITHUB_ACTIONS === 'true' || process.env.CODEBUILD_BUILD_ID)) {
        const code = /^[A-Z][A-Z0-9_]{0,63}$/.test(error.code || '') ? error.code : 'UNKNOWN';
        console.warn(`Dependency request failed ${JSON.stringify({key: resource, stage, code, status: missing ? 503 : 502})}`);
      }
      errorResponse(res, missing ? 503 : 502, 'UNAVAILABLE', missing ? `Missing published dependency ${canonicalKey(req.url)}` : 'Artifact unavailable');
    }
  }
  const server = http.createServer((req, res) => {
    const operation = handle(req, res);
    pending.add(operation);
    operation.finally(() => pending.delete(operation));
  });
  await new Promise((accept, reject) => {
    server.once('error', reject);
    server.listen(port, host, () => { server.removeListener('error', reject); accept(); });
  });
  const actualHost = host.includes(':') ? `[${host}]` : host;
  return {url: `http://${actualHost}:${server.address().port}`, async close() {
    const closed = new Promise((accept, reject) => server.close(error => error ? reject(error) : accept()));
    server.closeIdleConnections();
    await closed;
    // Closed sockets do not imply that async handlers have finished using their backend.
    await Promise.all(pending);
  }};
}

function isPackageIndex(key) {
  const route = parseKey(key);
  return Boolean(route.npmMetadata || route.pypiMetadata || route.graalpyMetadata || route.graalpyPatchIndex || route.terraformIndex) ||
    /^\/raw\/alpine\/(?:v[0-9]+\.[0-9]+|edge)\/(?:main|community|testing)\/[a-z0-9_]+\/APKINDEX\.tar\.gz$/.test(key);
}

module.exports = {isPackageIndex, startProxy, fetchPublic, validateKey, canonicalKey, pinnedRawDigest: key => pinnedRawArtifacts[key]};

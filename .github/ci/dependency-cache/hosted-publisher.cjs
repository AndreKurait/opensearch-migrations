'use strict';
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const github = require('./github-store.cjs');
const {fetchPublic, isPackageIndex} = require('./proxy.cjs');
const {isFreshEntry} = require('./receipts.cjs');
const {githubReceipt, receiptKeys} = require('./cli.cjs');

async function publish() {
  const env = process.env;
  const trial = env.CI_TRIAL_CATALOG === 'true';
  const main = env.GITHUB_REF === 'refs/heads/main';
  if (env.GITHUB_EVENT_NAME !== 'workflow_dispatch' ||
      (trial ? main || !env.GITHUB_REF?.startsWith('refs/heads/') || env.CI_CACHE_RECEIPT_KEY : !main))
    throw new Error('Expected main publication or a receipt-free feature-branch catalog trial');
  const token = env['INPUT_CATALOG-TOKEN'];
  const store = github.createStore(await github.loadToolkit());
  let previousKey;
  try { previousKey = await github.discoverPublicIndex({repository: env.GITHUB_REPOSITORY, branch: 'refs/heads/main', token}); }
  catch (error) { if (error.code !== 'CACHE_MISS') throw error; }
  if (trial && !previousKey) throw new Error('A catalog trial requires a published main index');
  const previous = previousKey && await store.openReader({indexKey: previousKey});
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'hosted-publisher-'));
  try {
    const entries = new Map((previous?.entries || []).map(row => [row.key, row]));
    const inventory = await github.inventoryBlobs(token, await require('./github-restore.cjs').cacheVersionCalculator());
    const source = path.join(dir, 'download');
    for (const receipt of env.CI_CACHE_RECEIPT_KEY ? receiptKeys(env.CI_CACHE_RECEIPT_KEY) : []) {
      for (const observation of await githubReceipt(receipt)) {
        const {key, digest} = observation;
        const known = entries.get(key);
        const accessed = Math.max(observation.accessed, known?.accessed || 0);
        if (digest && known?.digest === digest && isFreshEntry(known)) {
          entries.set(key, {...known, accessed});
          continue;
        }
        const data = await fetchPublic(key, source);
        const mutable = isPackageIndex(key) || /^\/v2\/.+\/manifests\/(?!sha256:)/.test(key);
        if ((digest && digest !== data?.digest && !(data && mutable)) || (observation.missing && data))
          throw new Error(`Origin disagrees with the receipt for ${key}`);
        const entry = {key, accessed, verifiedAt: Date.now(), ...(data || {missing: true, digest: null, size: 0, type: ''})};
        if (data) await store.saveObject(entry, source, inventory);
        await fs.rm(source, {force: true});
        entries.set(key, entry);
      }
    }
    const generation = env.GITHUB_RUN_ID.padStart(20, '0') + env.GITHUB_RUN_ATTEMPT.padStart(4, '0') + Date.now();
    const result = await store.publish({entries: [...entries.values()], inventory, generation, smallMavenPacks: true,
      async materialize(entry, file) {
        // New packs reuse the already verified individual objects. The store
        // verifies the bytes again before putting them into the archive.
        if (await store.restoreObject(entry, file)) return;
        const data = await fetchPublic(entry.key, file);
        if (data?.digest !== entry.digest) throw new Error(`Cannot restore evicted object for ${entry.key}`);
      }});
    console.log(`Published ${result.entries} paths and ${result.blobs} cache blobs (individual objects and Maven packs) on GitHub Actions.`);
  } finally {
    await previous?.close();
    await fs.rm(dir, {recursive: true, force: true});
  }
}
module.exports = {publish};

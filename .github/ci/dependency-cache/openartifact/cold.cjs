'use strict';
const {unavailableOrigin} = require('../origin-errors.cjs');

const fs = require('node:fs/promises');
const { randomUUID } = require('node:crypto');
const path = require('node:path');
const { fetchPublic, validateKey } = require('../proxy.cjs');

const {isFreshEntry, MAX_RECEIPT_ENTRIES} = require('../receipts.cjs');

async function openReadStore({ openReader, cold, reportMiss }) {
  let reader;
  try {
    reader = await openReader();
  } catch (error) {
    if (!cold || error.code !== 'CACHE_MISS') throw error;
    // An absent snapshot has no trusted rows. The ordinary PR broker can start with empty repositories.
  }
  const entries = reader?.entries || [];
  const known = new Map(entries.map((entry) => [entry.key, entry]));
  return {
    entries: cold ? entries.filter(entry => isFreshEntry(entry)) : entries,
    metrics: reader?.metrics,
    async resolve(key) {
      const expected = known.get(key);
      if (cold && expected && !isFreshEntry(expected)) {
        let reason = 'HTTP 404';
        try {
          const refreshed = await cold.resolve(key);
          if (refreshed || !expected.digest) return refreshed;
        } catch (error) {
          reason = unavailableOrigin(error);
          if (!expected.digest || !reason) throw error;
        }
        const verified = await reader.resolve(key);
        console.warn(`Dependency refresh returned ${reason}. Serving the last verified copy of ${key}.`);
        return verified;
      }
      if (reader) {
        try {
          return await reader.resolve(key);
        } catch (error) {
          if (error.code !== 'CACHE_MISS') throw error;
          reportMiss(key);
          if (!cold) throw error;
        }
      } else reportMiss(key);
      const item = await cold.resolve(key);
      if (expected && (item?.digest !== expected.digest || item?.size !== expected.size))
        throw new Error('Public origin no longer matches the published dependency');
      return item;
    },
    close: () => reader?.close(),
  };
}

// Ordinary PRs may need a newly introduced public dependency before main warms it.
// All data is ephemeral and each network download must share these job limits.
async function openColdStore(
  root,
  { fetchArtifact = fetchPublic, maxEntries = 2048, maxBytes = 4_000_000_000, maxObjectBytes = 1_000_000_000 } = {},
) {
  const dir = await fs.mkdtemp(path.join(root, 'uncached-public-'));
  const pending = new Map();
  let unreserved = maxBytes,
    closed = false;
  const observations = new Map();
  const inflight = new Set();
  const metrics = { originLookups: 0, originPayloadBytes: 0 };
  return {
    metrics,
    get observations() { return Array.from(observations.values()); },
    async resolve(key) {
      validateKey(key);
      if (closed) throw new Error('Cold dependency store closed');
      // The protected publisher can resolve a path even when this job's transfer fails.
      if (!observations.has(key) && observations.size >= MAX_RECEIPT_ENTRIES) throw new Error('Too many dependency requests');
      const observation = observations.get(key) || {key};
      observation.accessed = Date.now();
      observations.set(key, observation);
      if (pending.has(key)) return pending.get(key);
      if (pending.size >= maxEntries) throw new Error('Cold dependency budget exhausted');
      const dest = path.join(dir, randomUUID());
      const download = Promise.resolve().then(async () => {
        // A reserved transfer can complete far below its ceiling. Wait for it to release capacity before rejecting parallel small requests.
        while (inflight.size && unreserved < maxObjectBytes) await Promise.race(inflight);
        if (unreserved <= 0) throw new Error('Cold dependency budget exhausted');
        const allowance = Math.min(maxObjectBytes, unreserved);
        unreserved -= allowance;
        let release;
        const lease = new Promise((ok) => {
          release = ok;
        });
        inflight.add(lease);
        try {
          metrics.originLookups++;
          const entry = await fetchArtifact(key, dest, { maxBytes: allowance });
          if (entry) observation.digest = entry.digest;
          else observation.missing = true;
          metrics.originPayloadBytes += entry?.size || 0;
          unreserved += allowance - (entry?.size || 0);
          return entry ? { ...entry, path: dest } : null;
        } catch (error) {
          unreserved += allowance;
          pending.delete(key);
          throw error;
        } finally {
          inflight.delete(lease);
          release();
        }
      });
      pending.set(key, download);
      return download;
    },
    async close() {
      closed = true;
      await Promise.allSettled(pending.values());
      await fs.rm(dir, { recursive: true, force: true });
    },
  };
}

module.exports = { openColdStore, openReadStore };

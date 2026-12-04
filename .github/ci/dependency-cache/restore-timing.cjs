'use strict';
const {createHash} = require('node:crypto');
const fs = require('node:fs/promises');
const path = require('node:path');
const prefix = 'Dependency cache restore timing ';
const phases = new Set(['queue', 'restore', 'metadata', 'archive', 'package-headers']);

// Record only an opaque cache identity and fixed diagnostic fields, never URLs,
// credentials, dependency paths, or exception text.
function startTiming(key, phase, attempt) {
  if (!phases.has(phase)) throw new Error('Invalid restore timing phase');
  const started = Date.now();
  return outcome => {
    const elapsedMs = Math.max(0, Date.now() - started);
    if (process.env.GITHUB_ACTIONS !== 'true' || (outcome === 'success' && elapsedMs < 10000)) return;
    const row = {objectId: createHash('sha256').update(key).digest('hex'), phase,
      startedAt: new Date(started).toISOString(), elapsedMs, outcome};
    if (attempt !== undefined) row.attempt = attempt;
    console.info(prefix + JSON.stringify(row));
  };
}

async function preserveRestoreTiming(dir, log) {
  const records = [];
  for (const line of log.split('\n')) {
    if (!line.startsWith(prefix)) continue;
    let row;
    try { row = JSON.parse(line.slice(prefix.length)); } catch { continue; }
    if (!row || !/^[a-f0-9]{64}$/.test(row.objectId) || !phases.has(row.phase) ||
        !['success', 'failure'].includes(row.outcome) ||
        !Number.isSafeInteger(row.elapsedMs) || row.elapsedMs < 0 ||
        typeof row.startedAt !== 'string' ||
        !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(row.startedAt) ||
        !Number.isFinite(Date.parse(row.startedAt)) ||
        (row.attempt !== undefined && (!Number.isInteger(row.attempt) || row.attempt < 1 || row.attempt > 5))) continue;
    const clean = {objectId: row.objectId, phase: row.phase, startedAt: row.startedAt,
      elapsedMs: row.elapsedMs, outcome: row.outcome};
    if (row.attempt !== undefined) clean.attempt = row.attempt;
    records.push(clean);
  }
  if (!records.length) return null;
  const file = path.join(dir, 'cache-restore-timing.json');
  await fs.writeFile(file, JSON.stringify({version: 1, records}), {mode: 0o600});
  for (const row of records) console.info(prefix + JSON.stringify(row));
  return file;
}

module.exports = {startTiming, preserveRestoreTiming};

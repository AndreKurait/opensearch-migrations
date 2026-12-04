'use strict';
const fs = require('node:fs/promises');
const path = require('node:path');
const prefix = 'Dependency cache HTTP evidence ';

function readHttpEvidence(log) {
  const records = [];
  for (const line of log.split('\n')) {
    if (!line.startsWith(prefix)) continue;
    let value;
    try { value = JSON.parse(line.slice(prefix.length)); } catch { continue; }
    if (!value || !/^[a-f0-9]{64}$/.test(value.objectId) ||
        !Number.isInteger(value.attempt) || value.attempt < 1 || value.attempt > 5 ||
        !Number.isInteger(value.status) || value.status < 100 || value.status > 599 ||
        typeof value.startedAt !== 'string' ||
        !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(value.startedAt) ||
        !Number.isFinite(Date.parse(value.startedAt)) ||
        !Number.isSafeInteger(value.elapsedMs) || value.elapsedMs < 0) continue;
    const row = {objectId: value.objectId, attempt: value.attempt, status: value.status,
      startedAt: value.startedAt, elapsedMs: value.elapsedMs};
    for (const [key, pattern] of [
      ['serviceErrorCode', /^[A-Za-z][A-Za-z0-9]{0,79}$/],
      ['serviceRequestId', /^[a-fA-F0-9-]{1,64}$/],
      ['retryAfterSeconds', /^[0-9]{1,8}$/],
    ]) {
      if (typeof value[key] === 'string' && pattern.test(value[key])) row[key] = value[key];
    }
    records.push(row);
  }
  return records;
}

async function preserveHttpEvidence(dir, log) {
  const failures = readHttpEvidence(log);
  if (!failures.length) return null;
  const file = path.join(dir, 'cache-http-evidence.json');
  await fs.writeFile(file, JSON.stringify({version: 1, failures}), {mode: 0o600});
  for (const row of failures) console.info(prefix + JSON.stringify(row));
  return file;
}
module.exports = {readHttpEvidence, preserveHttpEvidence};

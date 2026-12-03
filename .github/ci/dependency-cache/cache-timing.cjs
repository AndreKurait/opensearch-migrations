'use strict';

// Diagnostic branch only: retain timestamps, never URLs, credentials or error text.
const {createHash} = require('node:crypto');
const events = new Set([
  'queued', 'started', 'verified', 'failed', 'metadata-start', 'metadata-end',
  'archive-start', 'archive-headers', 'archive-end', 'archive-failed',
]);
function timing(event, key, attempt) {
  if (process.env.CI_DEPENDENCY_CACHE_TIMING !== '1' || !events.has(event)) return;
  const id = createHash('sha256').update(String(key)).digest('hex');
  console.log('Dependency cache timing ' + JSON.stringify({
    at: new Date().toISOString(), event, id,
    ...(Number.isInteger(attempt) && attempt >= 1 && attempt <= 5 ? {attempt} : {}),
  }));
}
function timingRecords(log) {
  const records = [];
  for (const line of log.split('\n')) {
    if (!line.startsWith('Dependency cache timing ')) continue;
    let row;
    try { row = JSON.parse(line.slice('Dependency cache timing '.length)); } catch { continue; }
    if (!events.has(row.event) || !/^[a-f0-9]{64}$/.test(row.id) ||
        !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(row.at)) continue;
    records.push({at: row.at, event: row.event, id: row.id,
      ...(Number.isInteger(row.attempt) && row.attempt >= 1 && row.attempt <= 5 ? {attempt: row.attempt} : {})});
  }
  return records;
}
module.exports = {timing, timingRecords};

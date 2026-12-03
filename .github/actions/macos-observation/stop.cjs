'use strict';
const fs = require('node:fs/promises');
const path = require('node:path');
const {setTimeout: delay} = require('node:timers/promises');

(async () => {
  const dir = process.env.STATE_observation_dir;
  if (!dir) return;
  const pid = Number(process.env.STATE_observation_pid);
  if (!Number.isSafeInteger(pid) || pid < 2) throw new Error('Invalid observation worker PID');
  try { process.kill(pid, 'SIGTERM'); } catch (error) { if (error.code !== 'ESRCH') throw error; }
  for (let i = 0; i < 100; i++) {
    if (await fs.access(path.join(dir, 'done')).then(() => true, () => false)) {
      const manifest = await fs.readFile(path.join(dir, 'published.jsonl'), 'utf8').catch(() => '');
      console.log(`Durable macOS checkpoints confirmed: ${manifest.trim().split('\n').filter(Boolean).length}`);
      return;
    }
    await delay(1000);
  }
  throw new Error('Observation worker did not confirm shutdown');
})().catch(error => { console.error(error.message); process.exitCode = 1; });

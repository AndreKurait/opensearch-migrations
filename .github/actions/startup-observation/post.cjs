'use strict';
const fs = require('node:fs/promises');
const path = require('node:path');
const {setTimeout: delay} = require('node:timers/promises');
(async () => {
  const dir = process.env.STATE_startup_dir;
  const pid = Number(process.env.STATE_startup_pid);
  if (!dir || !path.basename(dir).startsWith('startup-observation-') || !Number.isSafeInteger(pid)) return;
  try { process.kill(pid, 'SIGTERM'); } catch (error) { if (error.code !== 'ESRCH') throw error; }
  for (let i = 0; i < 90; i++) {
    if (await fs.access(path.join(dir, 'done')).then(() => true, () => false)) return;
    await delay(1000);
  }
  throw new Error('Startup observer shutdown was not confirmed');
})().catch(error => { console.error(error.message); process.exitCode = 1; });

'use strict';
const {spawn} = require('node:child_process');
const fs = require('node:fs/promises');
const path = require('node:path');
const {setTimeout: delay} = require('node:timers/promises');

(async () => {
  if (process.platform !== 'darwin' || process.env.RUNNER_ENVIRONMENT !== 'github-hosted')
    throw new Error('Requires a disposable hosted macOS runner');
  const dir = await fs.mkdtemp(path.join(process.env.RUNNER_TEMP, 'macos-observation-'));
  const log = await fs.open(path.join(dir, 'private-worker.log'), 'wx', 0o600);
  const child = spawn(process.execPath, [path.join(__dirname, 'worker.cjs'), dir], {
    detached: true, stdio: ['ignore', log.fd, log.fd], env: {...process.env},
  });
  child.unref();
  await log.close();
  await fs.appendFile(process.env.GITHUB_STATE, `observation_dir=${dir}\nobservation_pid=${child.pid}\n`);
  for (let i = 0; i < 100; i++) {
    if (await fs.access(path.join(dir, 'ready')).then(() => true, () => false)) return;
    if (await fs.access(path.join(dir, 'failed')).then(() => true, () => false))
      throw new Error('Initial observation checkpoint could not be published');
    try { process.kill(child.pid, 0); } catch { throw new Error('Observation worker exited'); }
    await delay(1000);
  }
  throw new Error('Initial observation checkpoint was not confirmed');
})().catch(error => { console.error(error.message); process.exitCode = 1; });

'use strict';
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const {spawn} = require('node:child_process');
const {setTimeout: delay} = require('node:timers/promises');

(async () => {
  if (process.platform !== 'linux' || process.env.RUNNER_ENVIRONMENT !== 'github-hosted' ||
      process.env.GITHUB_REPOSITORY !== 'AndreKurait/opensearch-migrations' ||
      process.env.GITHUB_REF !== 'refs/heads/ci/diagnose-linux22-fixed-agent' ||
      process.env.GITHUB_EVENT_NAME !== 'workflow_dispatch')
    throw new Error('Requires the dedicated trusted startup diagnostic');
  const hosts = new Set();
  for (const key of ['ACTIONS_RUNTIME_URL', 'ACTIONS_CACHE_URL', 'ACTIONS_RESULTS_URL']) {
    if (!process.env[key]) continue;
    const url = new URL(process.env[key]);
    if (url.protocol !== 'https:' || url.username || url.password || url.port ||
        !/^(?:[a-z0-9-]+\.)+(?:actions\.githubusercontent\.com|githubapp\.com)$/.test(url.hostname))
      throw new Error('Unexpected runtime service hostname');
    hosts.add(url.hostname);
  }
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'startup-observation-'));
  await fs.chmod(dir, 0o700);
  await fs.writeFile(path.join(dir, 'config.json'), JSON.stringify({
    run: process.env.GITHUB_RUN_ID, attempt: process.env.GITHUB_RUN_ATTEMPT,
    sha: process.env.GITHUB_SHA, runtimeHosts: [...hosts],
  }), {mode: 0o600});
  const log = await fs.open(path.join(dir, 'private-worker.log'), 'wx', 0o600);
  const child = spawn('/usr/bin/python3', ['-I', path.join(__dirname, 'worker.py'), dir], {
    detached: true, stdio: ['ignore', log.fd, log.fd],
    env: {PATH: '/usr/bin:/bin:/usr/sbin:/sbin', RUNNER_TEMP: process.env.RUNNER_TEMP,
      STARTUP_OBSERVATION_TOKEN: process.env.STARTUP_OBSERVATION_TOKEN || ''},
  });
  child.unref();
  await log.close();
  await fs.appendFile(process.env.GITHUB_STATE, `startup_dir=${dir}\nstartup_pid=${child.pid}\n`);
  for (let i = 0; i < 90; i++) {
    if (await fs.access(path.join(dir, 'ready')).then(() => true, () => false)) return;
    if (await fs.access(path.join(dir, 'failed')).then(() => true, () => false))
      throw new Error('Initial startup evidence publication failed');
    try { process.kill(child.pid, 0); } catch { throw new Error('Startup observer exited'); }
    await delay(1000);
  }
  throw new Error('Initial startup evidence was not confirmed');
})().catch(error => { console.error(error.message); process.exitCode = 1; });

const {execFile} = require('node:child_process');
const {promisify} = require('node:util');
const fs = require('node:fs/promises');
const path = require('node:path');
const run = promisify(execFile);
const hosts = new Set(['launch.actions.githubusercontent.com']);
const sources = {};
for (const name of ['ACTIONS_RUNTIME_URL', 'ACTIONS_CACHE_URL', 'ACTIONS_RESULTS_URL']) {
  if (!process.env[name]) continue;
  const url = new URL(process.env[name]);
  if (url.protocol !== 'https:' || url.port || url.username || url.password ||
      !/^(?:[a-z0-9-]+\.)+(?:actions\.githubusercontent\.com|githubapp\.com)$/.test(url.hostname))
    throw new Error('Unrecognized action runtime service hostname');
  sources[name] = url.hostname;
  hosts.add(url.hostname);
}
const query = 'import ipaddress,json,socket,sys;print(json.dumps(sorted({r[4][0] for r in socket.getaddrinfo(sys.argv[1],443,type=socket.SOCK_STREAM) if ipaddress.ip_address(r[4][0]).is_global})))';
const results = await Promise.all([...hosts].map(async host => {
  try {
    const {stdout} = await run('/usr/bin/python3', ['-I', '-c', query, host], {
      timeout: 8000, killSignal: 'SIGKILL', maxBuffer: 65536,
      env: {PATH: '/usr/bin:/bin'},
    });
    return {host, addresses: JSON.parse(stdout)};
  } catch {
    return {host, error: 'DNS_LOOKUP_FAILED'};
  }
}));
await fs.writeFile(path.join(process.env.RUNNER_TEMP, 'runtime-dns-metadata.json'),
  JSON.stringify({sources, results}), {mode: 0o600});
if (!sources.ACTIONS_RUNTIME_URL || results.some(row => row.error || !row.addresses.length))
  throw new Error('Runtime DNS refresh incomplete; inspect the hostname-only report');
core.info(`Refreshed ${hosts.size} action-runtime DNS names under the existing policy.`);

'use strict';
const {execFile} = require('node:child_process');
const fs = require('node:fs/promises');
const path = require('node:path');
const os = require('node:os');
const net = require('node:net');
const tls = require('node:tls');
const {promisify} = require('node:util');
const {pathToFileURL} = require('node:url');
const run = promisify(execFile);
const {timingRecords} = require('../../ci/dependency-cache/cache-timing.cjs');
const safeCode = error => /^[A-Z0-9_]{1,48}$/.test(String(error?.code)) ? String(error.code) : 'OBSERVATION_FAILED';

function processes(text) {
  const rows = [];
  for (const line of text.split('\n')) {
    const match = line.trim().match(/^(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+([\d.]+)\s+(.+)$/);
    if (!match) continue;
    const name = path.basename(match[6]);
    if (!/^(?:java|node|Runner\.Worker|Runner\.Listener|python3(?:\.\d+)?|zstd|sandbox-exec)$/.test(name)) continue;
    rows.push({pid: Number(match[1]), parent: Number(match[2]), uid: Number(match[3]),
      rssKiB: Number(match[4]), cpuPercent: Number(match[5]), name});
  }
  return rows.sort((a, b) => b.rssKiB - a.rssKiB).slice(0, 100);
}

function runtimeHosts(env) {
  const hosts = new Set();
  for (const key of ['ACTIONS_RUNTIME_URL', 'ACTIONS_CACHE_URL', 'ACTIONS_RESULTS_URL']) {
    if (!env[key]) continue;
    const url = new URL(env[key]);
    if (url.protocol !== 'https:' || url.port || url.username || url.password ||
        !/^(?:[a-z0-9-]+\.)+(?:actions\.githubusercontent\.com|githubapp\.com)$/.test(url.hostname))
      throw new Error('Invalid observation service hostname');
    hosts.add(url.hostname);
  }
  return [...hosts];
}

async function command(file, args) {
  try {
    const {stdout} = await run(file, args, {timeout: 8000, killSignal: 'SIGKILL', maxBuffer: 262144});
    return {ok: true, stdout};
  } catch (error) { return {ok: false, error: safeCode(error)}; }
}

async function runnerServiceHosts() {
  try {
    // Reuse the guard's settings discovery/validation rather than interpreting
    // runner configuration (which may contain credentials) a second way.
    const guard = path.resolve(__dirname, '../../ci/network/darwin_guard.py');
    const script = 'import json,runpy,sys;g=runpy.run_path(sys.argv[1]);' +
      'print(json.dumps(sorted({h for root in g["runner_roots"]() for h in g["runner_service_hosts"](root)})))';
    const result = await command('/usr/bin/python3', ['-I', '-c', script, guard]);
    if (!result.ok) return {available: false, error: result.error};
    const endpoints = JSON.parse(result.stdout);
    if (!Array.isArray(endpoints) || endpoints.length > 32 ||
        !endpoints.every(host => typeof host === 'string' &&
          /^(?:[a-z0-9-]+\.)+(?:actions\.githubusercontent\.com|githubapp\.com):443$/.test(host)))
      throw new Error('Invalid runner service hostnames');
    return {available: true, hosts: endpoints.map(host => host.slice(0, -4))};
  } catch (error) { return {available: false, error: safeCode(error)}; }
}

function serviceConnection(host) {
  return new Promise(resolve => {
    let settled = false;
    const socket = tls.connect({host, port: 443, servername: host, rejectUnauthorized: true});
    const finish = result => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      socket.destroy();
      resolve({host, ...result});
    };
    const timer = setTimeout(() => finish({connected: false, error: 'ETIMEDOUT'}), 3000);
    socket.once('secureConnect', () => finish({connected: true}));
    socket.once('error', error => finish({connected: false, error: safeCode(error)}));
  });
}

async function trustedLoopback() {
  const server = net.createServer(socket => socket.end());
  try {
    await new Promise((ok, fail) => {
      server.once('error', fail);
      server.listen(0, '127.0.0.1', ok);
    });
    return await new Promise(resolve => {
      const socket = net.connect(server.address().port, '127.0.0.1');
      let settled = false;
      const finish = result => {
        if (settled) return;
        settled = true; clearTimeout(timer); socket.destroy(); resolve(result);
      };
      const timer = setTimeout(() => finish({connected: false, error: 'ETIMEDOUT'}), 2000);
      socket.once('connect', () => finish({connected: true}));
      socket.once('error', error => finish({connected: false, error: safeCode(error)}));
    });
  } finally { await new Promise(resolve => server.close(resolve)); }
}

async function cacheTimings() {
  try {
    const socket = process.env.CI_DEPENDENCY_PROXY_SOCKET;
    if (!socket) return {available: false};
    const dir = await fs.realpath(path.dirname(socket));
    const temp = await fs.realpath(process.env.RUNNER_TEMP);
    if (!dir.startsWith(temp + path.sep) || !path.basename(dir).startsWith('dependency-proxy-'))
      throw new Error('Unexpected service directory');
    const file = await fs.open(path.join(dir, 'service.log'), 'r');
    try {
      const stat = await file.stat();
      const bytes = Math.min(stat.size, 4 * 1024 * 1024);
      const buffer = Buffer.alloc(bytes);
      await file.read(buffer, 0, bytes, stat.size - bytes);
      return {available: true, tailOnly: stat.size > bytes, records: timingRecords(buffer.toString('utf8'))};
    } finally { await file.close(); }
  } catch (error) { return {available: false, error: safeCode(error)}; }
}

async function snapshot() {
  const runnerSettings = await runnerServiceHosts();
  const hosts = [...new Set([...runtimeHosts(process.env), ...(runnerSettings.hosts || [])])];
  const [ps, memory, ipc, networkRules, pfStatistics, loopback, services, timing, disk] = await Promise.all([
    command('/bin/ps', ['-axo', 'pid=,ppid=,uid=,rss=,pcpu=,comm=']),
    command('/usr/bin/vm_stat', []),
    command('/usr/bin/sudo', ['-n', '/sbin/pfctl', '-a', 'com.apple/migrations-egress/gradle-ipc', '-vvs', 'rules']),
    command('/usr/bin/sudo', ['-n', '/sbin/pfctl', '-a', 'com.apple/migrations-egress', '-vvs', 'rules']),
    command('/usr/bin/sudo', ['-n', '/sbin/pfctl', '-si']),
    trustedLoopback(), Promise.all(hosts.map(serviceConnection)),
    cacheTimings(), fs.statfs(process.env.RUNNER_TEMP),
  ]);
  return {observedAt: new Date().toISOString(), loadAverage: os.loadavg(),
    memory: {freeBytes: os.freemem(), totalBytes: os.totalmem(), vmStat: memory.ok ? memory.stdout.slice(0, 8192) : memory},
    disk: {availableBytes: disk.bavail * disk.bsize, freeBytes: disk.bfree * disk.bsize},
    processes: ps.ok ? processes(ps.stdout) : ps,
    ipcRules: ipc.ok ? ipc.stdout.slice(0, 16384) : ipc,
    networkRules: networkRules.ok ? networkRules.stdout.slice(0, 16384) : networkRules,
    pfStatistics: pfStatistics.ok ? pfStatistics.stdout.slice(0, 8192) : pfStatistics,
    runnerSettings,
    trustedLoopback: loopback, serviceConnections: services, cacheTimings: timing};
}

async function upload(file, name) {
  const module = path.resolve(__dirname, '../../ci/dependency-cache/node_modules/@actions/artifact/lib/artifact.js');
  const {default: artifacts} = await import(pathToFileURL(module));
  const result = await artifacts.uploadArtifact(name, [file], path.dirname(file), {retentionDays: 3});
  if (!Number.isSafeInteger(result.id) || result.id < 1) throw new Error('Artifact upload unconfirmed');
  console.log('MACOS_CHECKPOINT ' + JSON.stringify({id: result.id}));
}

async function observe(dir) {
  let stopping = false, wake;
  const stop = () => { stopping = true; wake?.(); };
  process.on('SIGTERM', stop);
  process.on('SIGINT', stop);
  try {
    for (let index = 0; ; index++) {
      const file = path.join(dir, `checkpoint-${String(index).padStart(3, '0')}.json`);
      await fs.writeFile(file, JSON.stringify(await snapshot()), {mode: 0o600});
      const name = `macos-build-observation-${process.env.GITHUB_RUN_ID}-${process.env.GITHUB_RUN_ATTEMPT}-${index}`;
      try {
        const {stdout} = await run(process.execPath, [__filename, 'upload', file, name], {
          timeout: 60000, killSignal: 'SIGKILL', maxBuffer: 65536,
        });
        const row = stdout.split('\n').find(line => line.startsWith('MACOS_CHECKPOINT '));
        const result = JSON.parse(row?.slice('MACOS_CHECKPOINT '.length));
        if (!Number.isSafeInteger(result.id)) throw new Error('Invalid checkpoint receipt');
        await fs.appendFile(path.join(dir, 'published.jsonl'), JSON.stringify({name, id: result.id}) + '\n');
        if (index === 0) await fs.writeFile(path.join(dir, 'ready'), '');
      } catch (error) {
        if (index === 0) throw error;
        // Preserve a bounded diagnostic class locally; never replay SDK output.
        await fs.appendFile(path.join(dir, 'upload-errors.jsonl'), JSON.stringify({
          observedAt: new Date().toISOString(), index, error: safeCode(error),
        }) + '\n');
      }
      if (stopping) break;
      await new Promise(resolve => {
        const timer = setTimeout(() => { wake = null; resolve(); }, 120000);
        wake = () => { clearTimeout(timer); wake = null; resolve(); };
        if (stopping) wake();
      });
    }
  } catch (error) {
    await fs.writeFile(path.join(dir, 'failed'), safeCode(error));
    process.exitCode = 1;
  } finally { await fs.writeFile(path.join(dir, 'done'), ''); }
}

module.exports = {processes, runtimeHosts, runnerServiceHosts, trustedLoopback, safeCode};
if (require.main === module) {
  const task = process.argv[2] === 'upload'
    ? upload(process.argv[3], process.argv[4])
    : observe(process.argv[2]);
  task.catch(error => { console.error(safeCode(error)); process.exitCode = 1; });
}

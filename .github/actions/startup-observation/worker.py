"""Passive metadata only; publish through the existing GitHub API allowance."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import runpy
import signal
import subprocess
import sys
import threading
from urllib.parse import urlencode

REPO = 'AndreKurait/opensearch-migrations'
NAMES = {'Runner.Worker', 'Runner.Listener', 'node', 'python3', 'agent', 'java'}
PHASES = {'observer-main', 'before-runtime-dns', 'after-runtime-dns', 'after-custom-guard',
          'after-checkout', 'observation-wait'}
SAFE_ENV = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'}


def command(args):
    result = subprocess.run(args, capture_output=True, text=True, timeout=8, env=SAFE_ENV)
    expected_inactive = args[-2:] == ['is-active', 'agent.service'] and result.returncode in (3, 4)
    return result.stdout[:262144] if result.returncode == 0 or expected_inactive else None


def process_rows(text):
    rows = []
    for line in (text or '').splitlines():
        match = re.fullmatch(r'\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+([\d.]+)\s+(.+)', line)
        if not match:
            continue
        name = Path(match[6]).name
        cpu = float(match[5])
        if name not in NAMES or not math.isfinite(cpu):
            continue
        rows.append(dict(pid=int(match[1]), parent=int(match[2]), uid=int(match[3]),
                         rssKiB=int(match[4]), cpuPercent=cpu, name=name))
    return sorted(rows, key=lambda row: row['rssKiB'], reverse=True)[:30]


def connection_rows(text):
    rows = []
    for line in (text or '').splitlines():
        fields = line.split()
        owner = re.search(r'users:\(\("([^"]+)",pid=(\d+),', line)
        if len(fields) < 5 or not owner or owner[1] not in NAMES:
            continue
        try:
            address, port = fields[4].rsplit(':', 1)
            peer = ipaddress.ip_address(address.strip('[]'))
            if port != '443' or not peer.is_global or not re.fullmatch(r'[A-Z-]{1,20}', fields[0]):
                continue
        except ValueError:
            continue
        rows.append(dict(state=fields[0], peer=str(peer), port=443, pid=int(owner[2]), name=owner[1]))
    return rows[:40]


def bounded_history(rows):
    chosen = rows[:1] + rows[max(1, len(rows) - 7):]
    while len(json.dumps(chosen)) > 56000 and len(chosen) > 2:
        chosen.pop(1)
    if len(json.dumps(chosen)) > 56000:
        raise ValueError('Observation exceeds publication limit')
    return chosen


def dns_report(file):
    try:
        if file.is_symlink() or file.stat().st_size > 65536:
            return {'available': False}
        data = json.loads(file.read_text())
        hostname = re.compile(r'(?:[a-z0-9-]+\.)+(?:actions\.githubusercontent\.com|githubapp\.com)')

        def valid(value):
            return isinstance(value, str) and hostname.fullmatch(value)

        sources = {key: host for key, host in data.get('sources', {}).items()
                   if key in {'ACTIONS_RUNTIME_URL', 'ACTIONS_CACHE_URL', 'ACTIONS_RESULTS_URL'} and valid(host)}
        results = []
        for row in data.get('results', [])[:16]:
            if not isinstance(row, dict) or not valid(row.get('host')):
                continue
            addresses = []
            for value in row.get('addresses', [])[:16]:
                try:
                    address = ipaddress.ip_address(value)
                    if address.is_global:
                        addresses.append(str(address))
                except ValueError:
                    continue
            safe = {'host': row['host'], 'addresses': addresses}
            if row.get('error') == 'DNS_LOOKUP_FAILED':
                safe['error'] = 'DNS_LOOKUP_FAILED'
            results.append(safe)
        return {'available': True, 'sources': sources, 'results': results}
    except (OSError, ValueError, TypeError, AttributeError):
        return {'available': False}


def linux_snapshot(directory):
    action = Path(__file__).resolve().parent
    guard = runpy.run_path(str(action / '../../ci/network/linux_guard.py'))
    tasks = {
        'processes': ['/usr/bin/ps', '-eo', 'pid=,ppid=,uid=,rss=,pcpu=,comm='],
        'connections': ['/usr/bin/ss', '-H', '-tnp'],
        'rules': ['/usr/bin/sudo', '-n', '/usr/sbin/iptables', '-w', '2', '-S', 'OUTPUT'],
        'agent': ['/usr/bin/systemctl', 'is-active', 'agent.service'],
    }
    values = {}
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = {name: executor.submit(command, argv) for name, argv in tasks.items()}
        for name, future in futures.items():
            try:
                values[name] = future.result()
            except (OSError, subprocess.TimeoutExpired):
                values[name] = None
    pairs = guard['allowed_pairs'](values['rules'] or '')
    memory = {}
    for line in Path('/proc/meminfo').read_text().splitlines():
        match = re.fullmatch(r'(MemTotal|MemAvailable|MemFree|SwapTotal|SwapFree):\s+(\d+) kB', line)
        if match:
            memory[match[1] + 'KiB'] = int(match[2])
    phase = 'before-observer-main'
    try:
        candidate = (directory / 'phase').read_text().strip()
        if candidate in PHASES:
            phase = candidate
    except OSError:
        pass
    stat = os.statvfs(directory)
    return {
        'at': datetime.now(timezone.utc).isoformat(), 'phase': phase,
        'load': list(os.getloadavg()), 'memory': memory, 'diskAvailableBytes': stat.f_bavail * stat.f_frsize,
        'processes': process_rows(values['processes']), 'connections': connection_rows(values['connections']),
        'agent': (values['agent'] or '').strip() if (values['agent'] or '').strip() in {
            'active', 'inactive', 'failed', 'activating', 'deactivating'} else 'unavailable',
        'dnsReport': dns_report(Path(os.environ.get('RUNNER_TEMP', '/tmp')) / 'runtime-dns-metadata.json'),
        'firewall': {
            'available': values['rules'] is not None, 'pairCount': len(pairs), 'pairs': pairs[:512],
            'pairsTruncated': len(pairs) > 512,
            'vendorReject': bool(re.search(r'^-A OUTPUT -o eth0 (?:-p all )?-j REJECT', values['rules'] or '', re.M)),
            'customJump': '-j MIGRATIONS_EGRESS' in (values['rules'] or ''),
        },
    }


def mac_connections(text):
    rows = []
    current = {}
    def flush():
        try:
            raw = current.get('peer', '')
            peer, port = raw.rsplit(':', 1)
            address = ipaddress.ip_address(peer.strip('[]'))
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                address = address.ipv4_mapped
            if (current.get('name') in {'Runner.Listener', 'Runner.Worker', 'node', 'dotnet'}
                    and address.is_global and port == '443'
                    and re.fullmatch(r'[A-Z_]{1,24}', current.get('state', ''))):
                rows.append(dict(pid=current['pid'], name=current['name'], peer=str(address),
                                 port=443, state=current['state']))
        except (ValueError, KeyError):
            pass
    for line in (text or '').splitlines():
        if line.startswith('p'):
            flush(); current = {}
            if line[1:].isdigit(): current['pid'] = int(line[1:])
        elif line.startswith('c'): current['name'] = line[1:]
        elif line.startswith('f'):
            flush(); current = {k: v for k, v in current.items() if k in {'pid', 'name'}}
        elif line.startswith('n') and '->' in line: current['peer'] = line.split('->', 1)[1]
        elif line.startswith('TST='): current['state'] = line[4:]
    flush()
    return sorted(rows, key=lambda r: r['name'] == 'node')[:40]


def mac_runtime_dns(directory, networks, complete):
    """Observe service DNS membership without authorizing addresses or opening TLS."""
    try:
        config = json.loads((directory / 'config.json').read_text())
        hosts = config['runtimeHosts']
        if not isinstance(hosts, list) or len(hosts) > 3:
            return []
        hosts = sorted(set(hosts) | {'api.github.com', 'broker.actions.githubusercontent.com'})
        if any(not isinstance(host, str) or not re.fullmatch(
                r'(?:[a-z0-9-]+\.)+(?:actions\.githubusercontent\.com|githubapp\.com)|api\.github\.com',
                host) for host in hosts):
            return []
    except (OSError, ValueError, KeyError, TypeError):
        return []
    query = ('import json,socket,sys;'
             'print(json.dumps(sorted({row[4][0] for row in '
             'socket.getaddrinfo(sys.argv[1],443,type=socket.SOCK_STREAM)})))')

    def resolve(host):
        try:
            result = command(['/usr/bin/python3', '-I', '-c', query, host])
            values = json.loads(result) if result is not None else None
            if not isinstance(values, list):
                return {'host': host, 'error': 'DNS_LOOKUP_FAILED'}
            addresses = []
            for value in values:
                address = ipaddress.ip_address(value)
                if not address.is_global:
                    continue
                present = any(address.version == net.version and address in net for net in networks)
                addresses.append({'address': str(address),
                                  'inAllowed443Table': present if present or complete else None})
            return {'host': host, 'addresses': addresses[:16]}
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            return {'host': host, 'error': 'DNS_LOOKUP_FAILED'}

    with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
        return list(pool.map(resolve, hosts))


def mac_snapshot(directory):
    tasks = {
        'processes': ['/bin/ps', '-axo', 'pid=,ppid=,uid=,rss=,pcpu=,comm='],
        'connections': ['/usr/sbin/lsof', '-nP', '+c', '0', '-iTCP:443', '-FpcfnT'],
        'memory': ['/usr/bin/vm_stat'],
        'outer': ['/usr/bin/sudo', '-n', '/sbin/pfctl', '-a', 'com.apple/migrations-egress', '-vvs', 'rules'],
        'ipc': ['/usr/bin/sudo', '-n', '/sbin/pfctl', '-a', 'com.apple/migrations-egress/gradle-ipc', '-vvs', 'rules'],
        'stats': ['/usr/bin/sudo', '-n', '/sbin/pfctl', '-si'],
        'table': ['/usr/bin/sudo', '-n', '/sbin/pfctl', '-a', 'com.apple/migrations-egress', '-t', 'migrations443', '-Tshow'],
    }
    values = {}
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futures = {k: pool.submit(command, v) for k, v in tasks.items()}
        for k, future in futures.items():
            try: values[k] = future.result()
            except (OSError, subprocess.SubprocessError): values[k] = None
    networks = []
    for line in (values['table'] or '').splitlines():
        try:
            network = ipaddress.ip_network(line.strip(), strict=False)
            if network.network_address.is_global: networks.append(network)
        except ValueError: pass
    complete = values['table'] is not None and len(values['table']) < 262144
    peers = mac_connections(values['connections'])
    for peer in peers:
        address = ipaddress.ip_address(peer['peer'])
        present = any(address in net for net in networks if address.version == net.version)
        peer['inAllowed443Table'] = present if present or complete else None
    # Only counters and rule text from our fixed private anchor, never process arguments.
    stat = os.statvfs(directory)
    return dict(at=datetime.now(timezone.utc).isoformat(), phase='passive-macos',
                load=list(os.getloadavg()), diskAvailableBytes=stat.f_bavail * stat.f_frsize,
                processes=process_rows(values['processes']), connections=peers,
                runtimeDns=mac_runtime_dns(directory, networks, complete),
                memory=(values['memory'] or '')[:1024],
                firewall=dict(outer=(values['outer'] or '')[:4096],
                              ipc=(values['ipc'] or '')[:4096], stats=(values['stats'] or '')[:2048],
                              publicTable=[str(n) for n in networks[:128]],
                              tableComplete=complete, tableCount=len(networks)))


def snapshot(directory):
    return mac_snapshot(directory) if sys.platform == 'darwin' else linux_snapshot(directory)


def observe(directory):
    token = os.environ.pop('STARTUP_OBSERVATION_TOKEN', '')
    config = json.loads((directory / 'config.json').read_text())
    if (not token or not re.fullmatch(r'[a-f0-9]{40}', config['sha']) or
            any(not re.fullmatch(r'[1-9][0-9]*', config[key]) for key in ('run', 'attempt'))):
        raise ValueError('Invalid observation identity')
    config = {key: config[key] for key in ('run', 'attempt', 'sha', 'runtimeHosts')}
    if (not isinstance(config['runtimeHosts'], list) or len(config['runtimeHosts']) > 3 or
            any(not isinstance(host, str) or not re.fullmatch(
                r'(?:[a-z0-9-]+\.)+(?:actions\.githubusercontent\.com|githubapp\.com)', host)
                for host in config['runtimeHosts'])):
        raise ValueError('Invalid observation hostnames')
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    name = f'Startup passive evidence / {config["run"]}-{config["attempt"]}'
    identity = f'startup-passive/{config["run"]}/{config["attempt"]}'
    check_id = None
    rows = []

    def api(method, endpoint, body=None):
        args = [('/opt/homebrew/bin/gh' if Path('/opt/homebrew/bin/gh').exists() else '/usr/local/bin/gh') if sys.platform == 'darwin' else 'gh', 'api', '--method', method, f'repos/{REPO}/{endpoint}']
        if body is not None:
            args += ['--input', '-']
        result = subprocess.run(args, input=json.dumps(body) if body is not None else None,
                                capture_output=True, text=True, timeout=20,
                                env={**SAFE_ENV, 'GH_TOKEN': token})
        result.check_returncode()
        return json.loads(result.stdout)

    try:
        while True:
            rows.append(snapshot(directory))
            output = {'title': f'Startup observation: {rows[-1]["phase"]}',
                      'summary': 'Passive diagnostic metadata; not a CI test result.\n\n```json\n' +
                      json.dumps({'identity': config, 'observations': bounded_history(rows)}, indent=None) + '\n```'}
            body = {'output': output}
            if stop.is_set():
                body.update(status='completed', conclusion='neutral')
            for attempt in range(3):
                try:
                    if check_id is None:
                        query = urlencode({'check_name': name, 'filter': 'all', 'per_page': 100})
                        existing = api('GET', f'commits/{config["sha"]}/check-runs?{query}')['check_runs']
                        matching = [row for row in existing if row.get('external_id') == identity]
                        if len(matching) > 1:
                            raise ValueError('Ambiguous observation identity')
                        if matching:
                            check_id = matching[0]['id']
                        else:
                            created = api('POST', 'check-runs', {
                                'name': name, 'external_id': identity, 'head_sha': config['sha'],
                                'status': 'in_progress', 'output': output,
                            })
                            check_id = created['id']
                    if type(check_id) is not int or check_id < 1:
                        raise ValueError('Invalid observation check')
                    api('PATCH', f'check-runs/{check_id}', body)
                    (directory / 'check.json').write_text(json.dumps({'id': check_id}))
                    (directory / 'ready').touch(mode=0o600)
                    break
                except (OSError, subprocess.SubprocessError, ValueError):
                    if attempt == 2:
                        if len(rows) == 1:
                            raise
                        break
                    stop.wait(1)
            if stop.is_set():
                break
            stop.wait(15 if len(rows) < 5 else 60)
    except Exception:
        (directory / 'failed').write_text('OBSERVATION_FAILED')
        raise
    finally:
        (directory / 'done').touch(mode=0o600)


if __name__ == '__main__':
    try:
        observe(Path(sys.argv[1]))
    except Exception:
        print('Startup observation failed.', file=sys.stderr)
        sys.exit(1)

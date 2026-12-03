"""Read-only ordered firewall metadata and numeric runtime TCP checks."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import shlex
import socket
import sys
import worker


def public_ipv4(value):
    try:
        address = ipaddress.ip_address(value)
        if address.version == 6 and address.ipv4_mapped:
            address = address.ipv4_mapped
        return str(address) if address.version == 4 and address.is_global else None
    except ValueError:
        return None


def ordered_rules(text, targets=None):
    rows = []
    fields = {'-o': 'interface', '-p': 'protocol', '--dport': 'port',
              '--uid-owner': 'uid', '--ctstate': 'state', '-j': 'target'}
    for index, line in enumerate((text or '').splitlines()):
        try:
            words = shlex.split(line)
        except ValueError:
            continue
        if len(words) < 2 or words[0] != '-A' or words[1] not in {'OUTPUT', 'MIGRATIONS_EGRESS'}:
            continue
        if targets is not None and '-d' in words and words.index('-d') + 1 < len(words):
            try:
                destination = ipaddress.ip_network(words[words.index('-d') + 1], strict=True)
                if not any(ipaddress.ip_address(address) in destination for address in targets):
                    continue
            except ValueError:
                continue
        row = {'index': index, 'chain': words[1]}
        for flag, key in fields.items():
            if flag not in words or words.index(flag) + 1 >= len(words):
                continue
            value = words[words.index(flag) + 1]
            choices = {'interface': {'eth0', 'lo', 'docker0', 'br+', 'cni+', 'veth+'},
                       'protocol': {'tcp', 'udp', 'all'}, 'port': {'443', '80', '53'},
                       'state': {'ESTABLISHED,RELATED', 'RELATED,ESTABLISHED'},
                       'target': {'ACCEPT', 'DROP', 'REJECT', 'MIGRATIONS_EGRESS'}}
            if (key == 'uid' and value.isdecimal() and len(value) <= 10) or value in choices.get(key, set()):
                row[key] = value
        if '-d' in words and words.index('-d') + 1 < len(words):
            value = words[words.index('-d') + 1]
            try:
                network = ipaddress.ip_network(value, strict=True)
                if network.version == 4 and network.prefixlen == 32 and network.network_address.is_global:
                    row['destination'] = str(network.network_address)
            except ValueError:
                pass
        rows.append(row)
    return rows[:1024]


def connect(address):
    result = {'address': address, 'port': 443}
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(3)
            sock.connect((address, 443))
        result['connected'] = True
    except OSError as error:
        result.update(connected=False, errorClass=type(error).__name__)
    return result


def main():
    directory = Path(os.environ['RUNNER_TEMP'])
    report = worker.dns_report(directory / 'runtime-dns-metadata.json')
    connections = worker.connection_rows(worker.command(['/usr/bin/ss', '-H', '-tnp']))
    addresses = {public_ipv4(value) for row in report.get('results', []) for value in row['addresses']}
    addresses.update(public_ipv4(row['peer']) for row in connections)
    addresses.discard(None)
    if len(addresses) > 32:
        raise ValueError('Unexpected number of runtime peers')
    rules = {}
    for chain in ['OUTPUT', 'MIGRATIONS_EGRESS']:
        text = worker.command(['/usr/bin/sudo', '-n', '/usr/sbin/iptables', '-w', '2', '-S', chain])
        rules[chain] = {'available': text is not None, 'orderedRules': ordered_rules(text, addresses)}
    with ThreadPoolExecutor(max_workers=8) as executor:
        checks = list(executor.map(connect, sorted(addresses)))
    result = {'at': datetime.now(timezone.utc).isoformat(), 'uid': os.getuid(),
              'dnsReport': report, 'connections': connections, 'rules': rules, 'tcp': checks}
    target = directory / ('post-policy-' + sys.argv[1] + '.json')
    if sys.argv[1] not in {'before', 'after', 'settled'}:
        raise ValueError('Invalid observation phase')
    target.write_text(json.dumps(result))
    target.chmod(0o600)


if __name__ == '__main__':
    main()

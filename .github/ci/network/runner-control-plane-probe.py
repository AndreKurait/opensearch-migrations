"""Read-only hosted diagnostic. Never print runner settings, credentials, or URL paths."""

import ctypes
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
from concurrent.futures import ThreadPoolExecutor


spec = importlib.util.spec_from_file_location(
    "guard", Path(os.environ["RUNNER_TEMP"]) / "darwin_guard.py"
)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
libproc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
libproc.proc_pidpath.restype = ctypes.c_int
processes = subprocess.check_output(
    ["/bin/ps", "-axww", "-o", "pid=", "-o", "comm="], text=True, timeout=10
)
actual_roots = set()
for line in processes.splitlines():
    fields = line.strip().split(None, 1)
    if len(fields) != 2 or Path(fields[1]).name not in ("Runner.Worker", "Runner.Listener"):
        continue
    buffer = ctypes.create_string_buffer(4096)
    if libproc.proc_pidpath(int(fields[0]), buffer, len(buffer)) > 0:
        executable = Path(os.fsdecode(buffer.value))
        actual_roots.add(executable.parent.parent)

expected_roots = guard.runner_roots()
expected_hosts = set().union(*(guard.runner_service_hosts(root) for root in expected_roots))
actual_hosts = set().union(*(guard.runner_service_hosts(root) for root in actual_roots))


def table(name):
    output = subprocess.check_output(
        ["/usr/bin/sudo", "-n", guard.PF, "-a", guard.ANCHOR, "-t", name, "-T", "show"],
        text=True,
        timeout=10,
    )
    return [ipaddress.ip_network(line.strip()) for line in output.splitlines() if line.strip()]


allowed = table("migrations443") + table("migrations_git")


def probe(endpoint):
    host = endpoint.rsplit(":", 1)[0]
    addresses = sorted(guard.addresses(host))
    result = {
        "host": host,
        "addresses": addresses,
        "addressesInFirewallTables": {
            address: any(ipaddress.ip_address(address) in network for network in allowed)
            for address in addresses
        },
    }
    try:
        with socket.create_connection((host, 443), timeout=5) as connection:
            with ssl.create_default_context().wrap_socket(connection, server_hostname=host):
                result["tlsReachable"] = True
    except (OSError, ssl.SSLError) as error:
        # Exception text can contain endpoint details; record only the diagnostic class.
        result.update(tlsReachable=False, error=type(error).__name__, errno=error.errno)
    return result


with ThreadPoolExecutor(max_workers=4) as pool:
    probes = list(pool.map(probe, sorted(actual_hosts | expected_hosts)))
print(
    "Runner control-plane diagnostic "
    + json.dumps(
        {
            "expectedRoots": sorted(map(str, expected_roots)),
            "actualRoots": sorted(map(str, actual_roots)),
            "settingsPresent": {
                str(root): [
                    str(file.relative_to(root))
                    for directory in (root, root / "cached")
                    for name in (".runner", ".runner_migrated")
                    if (file := directory / name).is_file()
                ]
                for root in expected_roots | actual_roots
            },
            "expectedServiceHosts": sorted(expected_hosts),
            "actualServiceHosts": sorted(actual_hosts),
            "serviceHostsMissedByDiscovery": sorted(actual_hosts - expected_hosts),
            "probes": probes,
        },
        sort_keys=True,
    ),
    flush=True,
)

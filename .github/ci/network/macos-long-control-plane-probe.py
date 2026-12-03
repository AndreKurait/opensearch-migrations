#!/usr/bin/env python3
"""Observe trusted runner connectivity without changing its firewall or exposing credentials."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
import datetime
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import time


def public_addresses(host):
    try:
        # A resolver stall must not prevent the next durable checkpoint.
        query = (
            "import json,socket,sys;"
            "print(json.dumps([r[4][0] for r in "
            "socket.getaddrinfo(sys.argv[1],443,type=socket.SOCK_STREAM)]))"
        )
        result = subprocess.run(
            [sys.executable, "-c", query, host],
            capture_output=True, text=True, check=True, timeout=8,
        )
        return sorted({
            str(ipaddress.ip_address(value))
            for value in json.loads(result.stdout)
            if ipaddress.ip_address(value).is_global
        })
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def connect(host, address):
    started = time.monotonic()
    try:
        with socket.create_connection((address, 443), timeout=3) as connection:
            with ssl.create_default_context().wrap_socket(connection, server_hostname=host):
                pass
        return {"connected": True, "seconds": round(time.monotonic() - started, 3)}
    except OSError as error:
        # Exception text can contain URLs or environment data in other clients.
        return {"connected": False, "errorType": type(error).__name__, "errno": error.errno}


def output(args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=10)
        return {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
    except subprocess.TimeoutExpired:
        return {"timedOut": True}


def runtime_diagnostics(guard):
    """Extract only public service hostnames, timestamps and known event counts."""
    roots = set(guard.runner_roots())
    processes = output(["/bin/ps", "-ax", "-o", "pid=", "-o", "comm="])
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    libproc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    libproc.proc_pidpath.restype = ctypes.c_int
    for line in processes.get("stdout", "").splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) != 2 or Path(fields[1]).name not in ("Runner.Listener", "Runner.Worker"):
            continue
        buffer = ctypes.create_string_buffer(4096)
        if libproc.proc_pidpath(int(fields[0]), buffer, len(buffer)) > 0:
            roots.add(Path(os.fsdecode(buffer.value)).parent.parent)
    hosts, summaries = set(), []
    markers = {
        "renewSuccess": "Successfully renew job",
        "renewError": "Catch exception during renew runner job",
        "renewRetryLimit": "Lock renewal has run out of retry",
        "renewCancelled": "job renew has been cancelled",
        "nullReference": "System.NullReferenceException",
        "requestTimeout": "The HTTP request timed out",
    }
    for root in roots:
        files = [
            file
            for pattern in ("Runner_*.log", "Worker_*.log")
            for file in sorted((root / "_diag").glob(pattern), key=lambda file: file.name)[-1:]
        ]
        for file in files:
            try:
                with file.open("rb") as stream:
                    head = stream.read(512 * 1024)
                    size = stream.seek(0, 2)
                    tail_offset = max(len(head), size - 512 * 1024)
                    stream.seek(tail_offset)
                    tail = stream.read(512 * 1024)
                # Preserve neither log text nor URL paths, queries, userinfo or tokens.
                text = (head + tail).decode("utf-8", errors="replace").replace("\\/", "/")
            except OSError:
                continue
            for host in re.findall(r"https://([a-zA-Z0-9.-]+)", text):
                host = host.lower()
                if host.endswith((".actions.githubusercontent.com", ".githubapp.com")):
                    hosts.add(host)
            events = {}
            for name, marker in markers.items():
                matches = [line for line in text.splitlines() if marker in line]
                times = []
                for line in matches[-5:]:
                    stamp = re.search(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d", line)
                    if stamp:
                        times.append(stamp.group(0))
                events[name] = {
                    "sampledCount": len(matches),
                    "times": times,
                }
            summaries.append({
                "file": file.name, "bytes": size, "sampledBytes": len(head) + len(tail),
                "events": events,
            })
    return hosts, summaries


def observe(guard, phase):
    hosts = {
        "api.github.com",
        "broker.actions.githubusercontent.com",
        "results-receiver.actions.githubusercontent.com",
        "actions-results-receiver-production.githubapp.com",
    }
    for root in guard.runner_roots():
        hosts.update(endpoint.rsplit(":", 1)[0] for endpoint in guard.runner_service_hosts(root))
    runtime_hosts, diagnostic_summaries = runtime_diagnostics(guard)
    hosts.update(runtime_hosts)
    with ThreadPoolExecutor(max_workers=8) as pool:
        names = sorted(hosts)
        resolved = dict(zip(names, pool.map(public_addresses, names)))
        pairs = [(host, address) for host, addresses in resolved.items() for address in addresses]
        results = list(pool.map(lambda pair: connect(*pair), pairs))
    connections = [
        {"host": host, "address": address, **result}
        for (host, address), result in zip(pairs, results)
    ]
    try:
        with socket.create_connection(("1.1.1.1", 443), timeout=2):
            control_connected = True
    except OSError:
        control_connected = False
    processes = output(["/bin/ps", "-ax", "-o", "comm=", "-o", "pcpu=", "-o", "rss="])
    # Deliberately exclude command arguments, environment, runner settings and tokens.
    process_rows = [
        line for line in processes.get("stdout", "").splitlines()
        if any(name in line for name in ("Runner.Listener", "Runner.Worker"))
    ]
    return {
        "observedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "phase": phase,
        "loadAverage": os.getloadavg(),
        "runnerProcesses": process_rows,
        "runtimeServiceHosts": sorted(runtime_hosts),
        "runnerDiagnosticEvents": diagnostic_summaries,
        "resolved": resolved,
        "connections": connections,
        "undeclaredControlConnected": control_connected,
        "allowed443": output([
            "sudo", "-n", "/sbin/pfctl", "-a", guard.ANCHOR,
            "-t", "migrations443", "-T", "show",
        ]),
        "pfStatus": output(["sudo", "-n", "/sbin/pfctl", "-si"]),
        "memory": output(["/usr/bin/vm_stat"]),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--guard", required=True)
    parser.add_argument("--directory", required=True)
    parser.add_argument("--phase", default="guarded")
    parser.add_argument("--seconds", type=int, default=0)
    parser.add_argument("--interval", type=int, default=45)
    args = parser.parse_args()
    if sys.platform != "darwin" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise RuntimeError("Requires a disposable GitHub-hosted macOS runner")
    if not 0 <= args.seconds <= 900 or not 1 <= args.interval <= 60:
        raise ValueError("Observation must be bounded")
    spec = importlib.util.spec_from_file_location("trusted_guard", args.guard)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    directory = Path(args.directory)
    directory.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + args.seconds
    while True:
        row = observe(guard, args.phase)
        name = str(time.time_ns()) + ".json"
        (directory / name).write_text(json.dumps(row, indent=2))
        print(json.dumps({
            "observedAt": row["observedAt"],
            "phase": row["phase"],
            "connections": row["connections"],
            "undeclaredControlConnected": row["undeclaredControlConnected"],
        }), flush=True)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(args.interval, remaining))


if __name__ == "__main__":
    main()

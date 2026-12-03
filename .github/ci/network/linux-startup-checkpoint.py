"""Trusted startup diagnostic: numeric peers only, without priming broker DNS."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def runtime_events(proc_root=Path("/proc")):
    """Retain service hostnames and event counts, never raw diagnostic log lines."""
    roots = set()
    for process in proc_root.iterdir():
        if not process.name.isdigit():
            continue
        try:
            executable = (process / "exe").resolve(strict=True)
        except OSError:
            continue
        if executable.name in ("Runner.Listener", "Runner.Worker"):
            roots.add(executable.parent.parent)
    hosts, summaries = set(), []
    markers = {
        "renewSuccess": "Successfully renew job",
        "renewError": "Catch exception during renew runner job",
        "renewRetryLimit": "Lock renewal has run out of retry",
        "requestTimeout": "The HTTP request timed out",
    }
    for root in roots:
        for pattern in ("Runner_*.log", "Worker_*.log"):
            for file in sorted((root / "_diag").glob(pattern))[-1:]:
                try:
                    with file.open("rb") as stream:
                        head = stream.read(512 * 1024)
                        size = stream.seek(0, 2)
                        stream.seek(max(len(head), size - 512 * 1024))
                        text = (head + stream.read(512 * 1024)).decode("utf-8", errors="replace").replace("\\/", "/")
                except OSError:
                    continue
                hosts.update(
                    host.lower() for host in re.findall(r"https://([a-zA-Z0-9.-]+)", text)
                    if host.lower().endswith((".actions.githubusercontent.com", ".githubapp.com"))
                )
                summaries.append({
                    "file": file.name, "bytes": size,
                    "sampledEventCounts": {name: text.count(marker) for name, marker in markers.items()},
                })
    return {"serviceHosts": sorted(hosts), "diagnosticEvents": summaries}


def runtime_dns(host):
    query = ("import json,socket,sys;print(json.dumps([r[4][0] for r in "
             "socket.getaddrinfo(sys.argv[1],443,type=socket.SOCK_STREAM)]))")
    try:
        result = subprocess.run(
            ["/usr/bin/sudo", "-n", "-u", "runner", sys.executable, "-c", query, host],
            capture_output=True, text=True, timeout=8, check=True,
        )
        return sorted({value for value in json.loads(result.stdout) if ipaddress.ip_address(value).is_global})
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(os.environ["RUNNER_TEMP"]) / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("vendor", "custom", "cleanup"))
    args = parser.parse_args()
    if os.geteuid() != 0 or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise RuntimeError("Requires a disposable hosted runner")
    guard = load("guard", "linux_guard.py")
    probe = load("probe", "linux-control-plane-probe.py")
    if args.phase == "cleanup":
        probe.cleanup()
        return
    directory = Path(os.environ["RUNNER_TEMP"]) / "linux-startup-checkpoints"
    directory.mkdir(exist_ok=True)
    report = {"phase": args.phase, "checkedAt": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    failure = None
    try:
        if args.phase == "custom":
            result = subprocess.run(
                [sys.executable, str(Path(os.environ["RUNNER_TEMP"]) / "linux_guard.py"), "install"],
                capture_output=True, timeout=120,
            )
            report["installExit"] = result.returncode
            result.check_returncode()
        peers = probe.peers_from_ss(probe.command(["ss", "-Htnp"], check=True).stdout)
        report["runnerPeers"] = peers
        report["policy"] = probe.snapshot(guard, peers)
        report["freshNumericConnections"] = probe.as_runner(sorted(set(peers) | {"1.1.1.1"}))
        if args.phase == "custom":
            result = subprocess.run(
                ["/usr/bin/sudo", "-n", "-u", "runner", sys.executable,
                 str(Path(os.environ["RUNNER_TEMP"]) / "linux_guard.py"), "probe"],
                capture_output=True, timeout=25,
            )
            report["originalProbeExit"] = result.returncode
            result.check_returncode()
        if os.environ.get("OBSERVE_RUNTIME") == "1":
            report["runtime"] = runtime_events()
            # The original vendor/custom numeric snapshots above never prime DNS.
            # Only after both have been preserved do we measure DNS-induced changes.
            if args.phase == "custom":
                hosts = report["runtime"]["serviceHosts"]
                with ThreadPoolExecutor(max_workers=4) as pool:
                    resolved = dict(zip(hosts, pool.map(runtime_dns, hosts)))
                    targets = sorted(set(peers) | {address for values in resolved.values() for address in values})
                    connections = list(pool.map(lambda address: probe.as_runner([address]), targets))
                report["afterExplicitRuntimeDns"] = {
                    "resolved": resolved, "numericConnections": connections,
                    "policy": probe.snapshot(guard, targets),
                }
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        failure = error
        report["errorType"] = type(error).__name__
    finally:
        # No subprocess output, settings, URL paths or environment are retained.
        (directory / f"{args.phase}.json").write_text(json.dumps(report, indent=2))
        print(json.dumps(report), flush=True)
    if failure:
        raise RuntimeError("Startup diagnostic failed; inspect its sanitized checkpoint") from None


if __name__ == "__main__":
    main()

"""Check vendor startup broker registration without installing the custom firewall."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(os.environ["RUNNER_TEMP"]) / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    if (
        os.geteuid() != 0 or sys.platform != "linux"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
        or Path("/var/lib/migrations-egress").exists()
    ):
        raise RuntimeError("Requires a fresh disposable hosted runner before custom guard installation")
    guard = load("guard", "linux_guard.py")
    probe = load("probe", "linux-control-plane-probe.py")
    guard.vendor_pairs(timeout=60)
    peers = probe.peers_from_ss(probe.command(["ss", "-Htnp"], check=True).stdout)
    report = {
        "runnerPeers": peers,
        "vendorBeforeDns": probe.snapshot(guard, peers),
        "connectionsBeforeDns": probe.as_runner(sorted(set(peers) | {"1.1.1.1"})),
    }
    print("Broker startup diagnostic " + json.dumps(report, sort_keys=True), flush=True)
    # Resolve only after recording numeric connections and the startup firewall.
    # A fresh DNS request must not contaminate that initial observation.
    code = (
        "import json,socket;"
        "print(json.dumps(sorted({r[4][0] for r in socket.getaddrinfo("
        "'broker.actions.githubusercontent.com',443,socket.AF_INET,socket.SOCK_STREAM)})))"
    )
    dns = subprocess.run(
        ["/usr/bin/sudo", "-n", "-u", "runner", sys.executable, "-c", code],
        capture_output=True, text=True, timeout=10, check=True,
    )
    broker_ips = json.loads(dns.stdout)
    report["brokerAddresses"] = broker_ips
    report["brokerConnections"] = probe.as_runner(broker_ips)
    report["vendorAfterDns"] = probe.snapshot(guard, peers)
    print("Broker startup diagnostic " + json.dumps(report, sort_keys=True), flush=True)
    before = report["connectionsBeforeDns"]["connections"]
    if not any(row["address"] in broker_ips and row["connected"] for row in before):
        raise RuntimeError("No existing broker peer was reachable before the diagnostic DNS lookup")
    if any(row["address"] == "1.1.1.1" and row["connected"] for row in before):
        raise RuntimeError("Undeclared external control was reachable")


if __name__ == "__main__":
    main()

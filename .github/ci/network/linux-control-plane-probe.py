"""Bounded hosted diagnostic: compare fresh runner TCP connections across guard install."""

import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import pwd
import signal
import socket
import subprocess
import sys
import time


def command(args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, timeout=15, **kwargs)


def peers_from_ss(text):
    peers = set()
    for line in text.splitlines():
        if not any(f'"{name}"' in line for name in ("Runner.Worker", "Runner.Listener")):
            continue
        fields = line.split()
        if len(fields) < 5 or fields[0] != "ESTAB":
            continue
        address, port = fields[4].rsplit(":", 1)
        if port != "443":
            continue
        try:
            address = ipaddress.ip_address(address.strip("[]"))
        except ValueError:
            continue
        address = getattr(address, "ipv4_mapped", None) or address
        if address.is_global:
            peers.add(str(address))
    return sorted(peers)


def connections(addresses):
    output = []
    for value in addresses:
        address = ipaddress.ip_address(value)
        if not address.is_global:
            raise ValueError("Only public numeric HTTPS peers are permitted")
        family = socket.AF_INET if address.version == 4 else socket.AF_INET6
        started = time.monotonic()
        row = {"address": str(address), "port": 443}
        try:
            # A numeric destination avoids DNS and cannot prime new vendor DNS permissions.
            with socket.socket(family, socket.SOCK_STREAM) as connection:
                connection.settimeout(2)
                connection.connect((str(address), 443))
                row["connected"] = True
        except OSError as error:
            row.update(connected=False, error=type(error).__name__, errno=error.errno)
        row["elapsedMs"] = round((time.monotonic() - started) * 1000)
        output.append(row)
    return output


def as_runner(addresses):
    account = pwd.getpwnam("runner")

    def drop_privileges():
        os.initgroups(account.pw_name, account.pw_gid)
        os.setgid(account.pw_gid)
        os.setuid(account.pw_uid)

    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--connect", json.dumps(addresses)],
        preexec_fn=drop_privileges,
        capture_output=True,
        text=True,
        timeout=25,
        check=True,
    )
    output = json.loads(result.stdout)
    if output["uid"] != account.pw_uid:
        raise RuntimeError("Connection probe did not run as the runner user")
    return output


def snapshot(guard, peers):
    rules = command(["iptables", "-w", "5", "-S", "OUTPUT"], check=True).stdout
    pairs = guard.allowed_pairs(rules)
    return {
        "interfaces": socket.if_nameindex(),
        "iptablesVersion": command(["iptables", "--version"], check=True).stdout.strip(),
        "outputRules": rules.splitlines(),
        "vendorPairs": pairs,
        "peerCoverageByCopiedPairs": {
            address: (address, "443") in pairs for address in peers
        },
    }


def cleanup():
    command(["systemctl", "stop", "migrations-egress-sync.service"])
    remaining = []
    for executable in ("iptables", "ip6tables"):
        for hook in ("OUTPUT", "FORWARD"):
            args = [executable, "-w", "5"]
            if command(args + ["-C", hook, "-j", "MIGRATIONS_EGRESS"]).returncode == 0:
                command(args + ["-D", hook, "-j", "MIGRATIONS_EGRESS"], check=True)
            if command(args + ["-C", hook, "-j", "MIGRATIONS_EGRESS"]).returncode == 0:
                remaining.append(f"{executable}/{hook}")
        command([executable, "-w", "5", "-F", "MIGRATIONS_EGRESS"])
        command([executable, "-w", "5", "-X", "MIGRATIONS_EGRESS"])
    if remaining:
        raise RuntimeError("Diagnostic guard jumps remain installed")
    return {"ownGuardJumpsRemoved": True, "vendorPolicyRetained": True}


def main():
    if (
        os.geteuid() != 0
        or sys.platform != "linux"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
        or Path("/var/lib/migrations-egress").exists()
    ):
        raise RuntimeError("Requires a fresh disposable hosted runner before custom guard install")
    guard_path = Path(os.environ["RUNNER_TEMP"]) / "linux_guard.py"
    spec = importlib.util.spec_from_file_location("guard", guard_path)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    guard.vendor_pairs(timeout=90)
    peers = peers_from_ss(command(["ss", "-Htnp"], check=True).stdout)
    report = {"runnerPeers": peers, "probeUser": "runner", "source": str(guard_path)}
    if not peers:
        print("Linux control-plane diagnostic " + json.dumps(report), flush=True)
        raise RuntimeError("No established public HTTPS runner peers were visible")
    targets = sorted(set(peers) | {"1.1.1.1"})
    report["vendorOnlyBefore"] = snapshot(guard, peers)
    report["connectionsBefore"] = as_runner(targets)
    # The runner connected before the vendor DNS proxy was installed. Re-resolve
    # its known broker hostname to test whether a cached address lacks a rule.
    # This is already an implicit vendor destination, never an arbitrary host.
    account = pwd.getpwnam("runner")

    def drop_privileges():
        os.initgroups(account.pw_name, account.pw_gid)
        os.setgid(account.pw_gid)
        os.setuid(account.pw_uid)

    resolved = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--resolve-broker"],
        preexec_fn=drop_privileges,
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    report["brokerDns"] = json.loads(resolved.stdout)
    if report["brokerDns"]["uid"] != account.pw_uid:
        raise RuntimeError("Broker DNS probe did not run as the runner user")
    targets = sorted(set(targets) | set(report["brokerDns"].get("addresses", [])))
    report["vendorAfterBrokerDns"] = snapshot(guard, targets)
    report["connectionsAfterBrokerDns"] = as_runner(targets)

    def alarm(_signal, _frame):
        raise TimeoutError("Bounded diagnostic deadline reached")

    signal.signal(signal.SIGALRM, alarm)
    signal.alarm(150)
    try:
        guard.install()
        report["withCustomGuard"] = snapshot(guard, peers)
        report["connectionsWithGuard"] = as_runner(targets)
        account = pwd.getpwnam("runner")
        # Exercise the original worker-user probe only after observing unchanged numeric peers.
        standard = subprocess.run(
            ["/usr/bin/sudo", "-n", "-u", account.pw_name, sys.executable, str(guard_path), "probe"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        report["originalProbe"] = {
            "exit": standard.returncode,
            "stdout": standard.stdout,
            "stderr": standard.stderr[-2000:],
        }
    except Exception as error:
        report["diagnosticError"] = type(error).__name__
        raise
    finally:
        signal.alarm(0)
        report["cleanup"] = cleanup()
        report["connectionsAfterOwnGuardRemoval"] = as_runner(targets)
        report["vendorOnlyAfter"] = snapshot(guard, peers)
        print("Linux control-plane diagnostic " + json.dumps(report, sort_keys=True), flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--connect"]:
        print(json.dumps({"uid": os.geteuid(), "connections": connections(json.loads(sys.argv[2]))}), flush=True)
    elif sys.argv[1:2] == ["--resolve-broker"]:
        output = {"uid": os.geteuid(), "host": "broker.actions.githubusercontent.com"}
        try:
            output["addresses"] = sorted({
                row[4][0] for row in socket.getaddrinfo(output["host"], 443, type=socket.SOCK_STREAM)
                if ipaddress.ip_address(row[4][0]).is_global
            })
        except OSError as error:
            output.update(error=type(error).__name__, errno=error.errno)
        print(json.dumps(output), flush=True)
    else:
        main()

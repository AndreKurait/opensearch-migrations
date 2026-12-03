"""Trusted startup diagnostic: numeric peers only, without priming broker DNS."""

import argparse
import datetime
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

"""Compare one pinned public action archive with and without the diagnostic PF anchor."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile


HOST = "codeload.github.com"
URL = f"https://{HOST}/actions/setup-java/tar.gz/c1e323688fd81a25caa38c78aa6df2d33d3e20d9"
spec = importlib.util.spec_from_file_location(
    "guard", Path(os.environ["RUNNER_TEMP"]) / "darwin_guard.py"
)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def table(name):
    output = subprocess.check_output(
        ["/usr/bin/sudo", "-n", guard.PF, "-a", guard.ANCHOR, "-t", name, "-T", "show"],
        text=True,
        timeout=10,
    )
    return [ipaddress.ip_network(line.strip()) for line in output.splitlines() if line.strip()]


def download(address):
    with tempfile.TemporaryDirectory(prefix="codeload-probe-") as folder:
        archive = Path(folder) / "action.tar.gz"
        args = [
            "/usr/bin/curl", "--disable", "--silent", "--show-error",
            "--noproxy", "*", "--connect-timeout", "5", "--max-time", "12",
            "--max-filesize", "10485760", "--output", str(archive),
            "--write-out",
            '{"status":"%{http_code}","remoteIp":"%{remote_ip}",'
            '"bytes":%{size_download},"seconds":%{time_total}}',
        ]
        if address:
            numeric = f"[{address}]" if ":" in address else address
            args += ["--resolve", f"{HOST}:443:{numeric}"]
        result = subprocess.run(
            args + [URL], capture_output=True, text=True, timeout=15,
            env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
        )
        output = {"requestedIp": address, "exit": result.returncode}
        try:
            output.update(json.loads(result.stdout))
        except ValueError:
            output["invalidCurlReport"] = True
        if archive.exists():
            output["fileBytes"] = archive.stat().st_size
            output["sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
        return output


addresses = sorted({
    row[4][0] for row in socket.getaddrinfo(HOST, 443, type=socket.SOCK_STREAM)
    if ipaddress.ip_address(row[4][0]).is_global
})
if not addresses or len(addresses) > 8:
    raise RuntimeError("Unexpected codeload address inventory")
allowed = table("migrations443") + table("migrations_git")
report = {
    "uid": os.getuid(),
    "host": HOST,
    "addresses": addresses,
    "addressesInTables": {
        address: any(ipaddress.ip_address(address) in network for network in allowed)
        for address in addresses
    },
    "proxyEnvironmentPresent": any(
        os.environ.get(key) for key in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
    ),
}
targets = [None, *addresses]
try:
    with ThreadPoolExecutor(max_workers=4) as pool:
        report["withGuard"] = list(pool.map(download, targets))
finally:
    # This disposable diagnostic never executes candidate code. The workflow also
    # has an EXIT trap so failure cannot leave this anchor installed.
    subprocess.run(
        ["/usr/bin/sudo", "-n", guard.PF, "-a", guard.ANCHOR, "-F", "rules"],
        capture_output=True, text=True, timeout=10, check=True,
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        report["afterGuardRemoval"] = list(pool.map(download, targets))
    print("Codeload PF diagnostic " + json.dumps(report, sort_keys=True), flush=True)

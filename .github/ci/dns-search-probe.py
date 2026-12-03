#!/usr/bin/env python3
"""Compare an observed Azure search suffix with the original pod resolver."""

import json
from pathlib import Path
import subprocess
import sys

RESOLVER = Path("/etc/resolv.conf")
# Inherited by both failing hosted runners; this is a diagnostic input, not a destination.
AZURE_SUFFIX = "h1nxfpcrgi0udcec3gtdmthicb.ftyx.internal.cloudapp.net"


def main():
    original = RESOLVER.read_text()
    nameservers = [line for line in original.splitlines() if line.startswith("nameserver ")]
    searches = "search ma.svc.cluster.local svc.cluster.local cluster.local " + AZURE_SUFFIX
    profiles = [
        ("original", original),
        ("azure-ndots5", "\n".join([searches, *nameservers, "options ndots:5"]) + "\n"),
        ("azure-ndots1", "\n".join([searches, *nameservers, "options ndots:1"]) + "\n"),
    ]
    lookup = (
        "import json,socket,sys; "
        "print(json.dumps(socket.getaddrinfo(sys.argv[1],10000,type=socket.SOCK_STREAM)))"
    )
    try:
        for profile, text in profiles:
            RESOLVER.write_text(text)
            print(json.dumps({"profile": profile, "resolver": text}), flush=True)
            for name in ("kubernetes.default.svc.cluster.local", "azurite.ma.svc.cluster.local"):
                for host in (name, name + "."):
                    record = {"profile": profile, "host": host}
                    try:
                        # Each process reloads resolv.conf, avoiding libc's per-process resolver cache.
                        result = subprocess.run(
                            [sys.executable, "-c", lookup, host],
                            text=True, capture_output=True, timeout=12,
                        )
                        record.update(
                            exitCode=result.returncode, stdout=result.stdout, stderr=result.stderr,
                        )
                    except subprocess.TimeoutExpired:
                        record["timeoutSeconds"] = 12
                    print(json.dumps(record), flush=True)
    finally:
        RESOLVER.write_text(original)
        print(json.dumps({"restoredResolver": RESOLVER.read_text()}), flush=True)


if __name__ == "__main__":
    main()

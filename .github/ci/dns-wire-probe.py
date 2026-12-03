#!/usr/bin/env python3
"""Record libc and direct DNS results inside a disposable diagnostic pod."""

import json
from pathlib import Path
import socket
import struct
import sys


def query(server, name, qtype, transport):
    packet = struct.pack("!6H", 0x4D41, 0x0100, 1, 0, 0, 0)
    packet += b"".join(bytes([len(label)]) + label.encode("ascii") for label in name.split("."))
    packet += b"\0" + struct.pack("!2H", qtype, 1)
    kind = socket.SOCK_DGRAM if transport == "udp" else socket.SOCK_STREAM
    with socket.socket(socket.AF_INET, kind) as client:
        client.settimeout(1.5)
        client.connect((server, 53))
        if transport == "udp":
            client.send(packet)
            reply = client.recv(65535)
        else:
            client.sendall(struct.pack("!H", len(packet)) + packet)

            def receive(size):
                data = b""
                while len(data) < size:
                    chunk = client.recv(size - len(data))
                    if not chunk:
                        raise EOFError("DNS stream ended early")
                    data += chunk
                return data

            reply = receive(struct.unpack("!H", receive(2))[0])
    ident, flags, questions, answers, authority, additional = struct.unpack("!6H", reply[:12])
    return {
        "id": ident,
        "rcode": flags & 15,
        "flags": flags,
        "questions": questions,
        "answers": answers,
        "authority": authority,
        "additional": additional,
        "wireHex": reply.hex(),
    }


def main():
    for file in ("/etc/resolv.conf", "/etc/nsswitch.conf", "/etc/hosts"):
        print(json.dumps({"file": file, "content": Path(file).read_text()}), flush=True)
    names = ("kubernetes.default.svc.cluster.local", "azurite.ma.svc.cluster.local")
    for name in names:
        for host in (name, name + "."):
            try:
                result = socket.getaddrinfo(host, 10000, type=socket.SOCK_STREAM)
            except OSError as error:
                result = repr(error)
            print(json.dumps({"libc": host, "result": result}), flush=True)
        for server in sys.argv[1:]:
            for qtype in (1, 28):
                for transport in ("udp", "tcp"):
                    record = {"server": server, "name": name, "qtype": qtype, "transport": transport}
                    try:
                        record.update(query(server, name, qtype, transport))
                    except (OSError, EOFError, ValueError, struct.error) as error:
                        record["error"] = repr(error)
                    print(json.dumps(record), flush=True)


if __name__ == "__main__":
    main()

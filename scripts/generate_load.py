"""Controlled load generator for demonstrating and verifying anomaly detection.

Usage (while ``resmon run`` is collecting, ideally with ``--interval-ms 1000``):

    python scripts/generate_load.py cpu --seconds 30            # all cores busy -> CPU episode
    python scripts/generate_load.py cpu --seconds 30 --workers 4
    python scripts/generate_load.py memory --seconds 30 --gib 2  # hold extra RAM
    python scripts/generate_load.py disk --seconds 20 --mib 512  # sustained write throughput
    python scripts/generate_load.py net --seconds 20 --mib 200   # ~10 MiB/s of network traffic

Network mode, ``--via``:
  loopback  TCP to 127.0.0.1. Counted on Linux; **invisible on Windows 11**, whose loopback fast
            path bypasses the interface counters (measured: 100 MiB sent -> 0 bytes counted).
  testnet   UDP datagrams to 192.0.2.1 (RFC 5737 TEST-NET-1, reserved for documentation, never a
            real host). They leave through the real adapter -- so they are counted as "sent" --
            and the first router drops them. Nothing is received; no host is contacted.
  Default: testnet on Windows, loopback elsewhere.

Every mode stops on its own after ``--seconds`` and cleans up after itself (the disk mode deletes
its scratch file). Nothing here needs administrator rights.
"""

from __future__ import annotations

import argparse
import multiprocessing as mp
import os
import socket
import sys
import tempfile
import threading
import time

MIB = 1024 * 1024


def _burn(deadline: float) -> None:
    x = 0
    while time.time() < deadline:
        x = (x * 1103515245 + 12345) & 0x7FFFFFFF


def cpu_load(seconds: float, workers: int) -> None:
    deadline = time.time() + seconds
    print(f"cpu: {workers} busy workers for {seconds:.0f} s")
    procs = [mp.Process(target=_burn, args=(deadline,)) for _ in range(workers)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join()


def memory_load(seconds: float, gib: float) -> None:
    size = int(gib * 1024 * MIB)
    print(f"memory: holding {gib:.1f} GiB for {seconds:.0f} s")
    block = bytearray(size)
    for i in range(0, size, 4096):  # touch every page so it is really resident
        block[i] = 1
    time.sleep(seconds)
    del block


def disk_load(seconds: float, mib: int) -> None:
    chunk = os.urandom(4 * MIB)
    deadline = time.time() + seconds
    written = 0
    fd, path = tempfile.mkstemp(prefix="resmon-load-", suffix=".bin")
    print(f"disk: rewriting a {mib} MiB scratch file for {seconds:.0f} s at {path}")
    try:
        with os.fdopen(fd, "wb", buffering=0) as handle:
            while time.time() < deadline:
                handle.seek(0)
                for _ in range(max(1, mib // 4)):
                    handle.write(chunk)
                    written += len(chunk)
                    if time.time() >= deadline:
                        break
                os.fsync(handle.fileno())
    finally:
        os.remove(path)
    print(f"disk: wrote {written / MIB:.0f} MiB ({written / MIB / seconds:.1f} MiB/s average)")


TEST_NET_1 = ("192.0.2.1", 9)  # RFC 5737 documentation address, discard port


def net_testnet(seconds: float, mib: int) -> None:
    """Paced UDP to TEST-NET-1: counted as sent bytes, dropped by the router, no host contacted."""
    target = mib * MIB
    rate = target / seconds
    block = os.urandom(1400)  # below a typical 1500-byte MTU: no IP fragmentation
    print(f"net: sending {mib} MiB of UDP to {TEST_NET_1[0]} (TEST-NET-1) in {seconds:.0f} s "
          f"(~{rate / MIB:.1f} MiB/s); only 'sent' rises, nothing is received")
    started = time.time()
    sent = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        while sent < target and time.time() - started < seconds:
            sock.sendto(block, TEST_NET_1)
            sent += len(block)
            if sent % (len(block) * 256) == 0:
                ahead = sent / rate - (time.time() - started)
                if ahead > 0:
                    time.sleep(ahead)
    print(f"net: sent {sent / MIB:.1f} MiB payload "
          f"(the adapter also counts ~3 % UDP/IP/Ethernet headers)")


def net_load(seconds: float, mib: int, via: str) -> None:
    """Send ``mib`` MiB paced evenly across ``seconds`` (see the module docstring for ``via``)."""
    if via == "testnet":
        net_testnet(seconds, mib)
        return
    if sys.platform == "win32":
        print("note: Windows does not count loopback traffic; the network chart will not move. "
              "Use --via testnet to see it.")
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    received = 0

    def sink() -> None:
        nonlocal received
        conn, _ = server.accept()
        with conn:
            while chunk := conn.recv(1 << 20):
                received += len(chunk)

    reader = threading.Thread(target=sink, daemon=True)
    reader.start()
    target = mib * MIB
    rate = target / seconds
    block = os.urandom(256 * 1024)
    print(f"net: sending {mib} MiB over loopback in {seconds:.0f} s (~{rate / MIB:.1f} MiB/s)")
    started = time.time()
    sent = 0
    with socket.create_connection(("127.0.0.1", port)) as client:
        while sent < target and time.time() - started < seconds:
            client.sendall(block)
            sent += len(block)
            ahead = sent / rate - (time.time() - started)
            if ahead > 0:
                time.sleep(ahead)
    reader.join(timeout=5)
    server.close()
    elapsed = time.time() - started
    print(f"net: sent {sent / MIB:.0f} MiB, received {received / MIB:.0f} MiB "
          f"({sent / MIB / elapsed:.1f} MiB/s average)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=["cpu", "memory", "disk", "net"])
    parser.add_argument("--seconds", type=float, default=30.0)
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 2)
    parser.add_argument("--gib", type=float, default=1.0)
    parser.add_argument("--mib", type=int, default=512)
    parser.add_argument("--via", choices=["loopback", "testnet"],
                        default="testnet" if sys.platform == "win32" else "loopback",
                        help="network mode path (default: testnet on Windows, loopback elsewhere)")
    args = parser.parse_args()
    if args.mode == "cpu":
        cpu_load(args.seconds, args.workers)
    elif args.mode == "memory":
        memory_load(args.seconds, args.gib)
    elif args.mode == "net":
        net_load(args.seconds, args.mib, args.via)
    else:
        disk_load(args.seconds, args.mib)
    print("done")


if __name__ == "__main__":
    main()

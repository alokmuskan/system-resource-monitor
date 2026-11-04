"""Controlled load generator for demonstrating and verifying anomaly detection.

Usage (while ``resmon run`` is collecting, ideally with ``--interval-ms 1000``):

    python scripts/generate_load.py cpu --seconds 30            # all cores busy -> CPU episode
    python scripts/generate_load.py cpu --seconds 30 --workers 4
    python scripts/generate_load.py memory --seconds 30 --gib 2  # hold extra RAM
    python scripts/generate_load.py disk --seconds 20 --mib 512  # sustained write throughput

Every mode stops on its own after ``--seconds`` and cleans up after itself (the disk mode deletes
its scratch file). Nothing here needs administrator rights.
"""

from __future__ import annotations

import argparse
import multiprocessing as mp
import os
import tempfile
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=["cpu", "memory", "disk"])
    parser.add_argument("--seconds", type=float, default=30.0)
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 2)
    parser.add_argument("--gib", type=float, default=1.0)
    parser.add_argument("--mib", type=int, default=512)
    args = parser.parse_args()
    if args.mode == "cpu":
        cpu_load(args.seconds, args.workers)
    elif args.mode == "memory":
        memory_load(args.seconds, args.gib)
    else:
        disk_load(args.seconds, args.mib)
    print("done")


if __name__ == "__main__":
    main()

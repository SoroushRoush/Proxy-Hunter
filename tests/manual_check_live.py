# -*- coding: utf-8 -*-
"""Step 3 live verification: grab a balanced sample, run the Checker on it.

    py tests\\manual_check_live.py [sample_per_proto]

Uses the real Grabber + Checker; no mocking. Prints live verdicts in the
canonical protocol://IP:PORT form and a per-protocol summary.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proxhunter.checker import Checker, detect_real_ip          # noqa: E402
from proxhunter.config import Settings                          # noqa: E402
from proxhunter.grabber import Grabber                          # noqa: E402


async def main(per_proto: int) -> int:
    settings = Settings(workers=200, timeout=5.0)
    print("[*] grabbing a fresh sample…")
    grabbed = await Grabber(settings).gather(log=lambda m: None)
    by_proto: dict = {}
    sample = []
    for p in grabbed:                      # take the first N of each proto
        if by_proto.get(p.proto, 0) >= per_proto:
            continue
        by_proto[p.proto] = by_proto.get(p.proto, 0) + 1
        sample.append(p)
    print(f"[*] sample: {len(sample)}  {dict(by_proto)}")

    real_ip = await detect_real_ip()
    print(f"[*] real IP: {real_ip or '?'} — checking…")

    checker = Checker(settings, real_ip=real_ip)
    t0 = asyncio.get_event_loop().time()
    live_lines: list = []

    def on_live(v):
        line = (f"  LIVE {v.url:<32} {v.latency_ms:>5}ms  {v.country or '--'}/{v.colo or '--':<4}"
                f"  exit={v.exit_ip:<16} {v.anonymity}")
        live_lines.append(line)

    async def on_progress(done, live, total):
        if done % 25 == 0 or done == total:
            rate = done / max(0.001, asyncio.get_event_loop().time() - t0)
            print(f"\r  progress {done}/{total} live={live} ({rate:.0f}/s)  ", end="", flush=True)

    stats = await checker.run(sample, on_live=on_live, on_progress=on_progress)
    print()
    for line in live_lines[:40]:
        print(line)
    print(f"\n[*] reasons: {checker.last_reasons}")
    print(f"[*] result: {stats}")
    return 0 if stats["live"] > 0 else 1


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    sys.exit(asyncio.run(main(n)))

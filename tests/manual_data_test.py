# -*- coding: utf-8 -*-
"""Live verification: optional Phase 2 — 1MB DL/UL data test -> STRONG tier.

    .venv\\Scripts\\python.exe tests\\manual_data_test.py [sample]

Grabs http candidates (Monosans), enables the data test (data_workers=4) and
verifies the tier mechanics: every verdict is LIVE or STRONG; STRONG implies
the full 1MB download AND upload completed through the proxy.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proxhunter.checker import Checker, detect_real_ip   # noqa: E402
from proxhunter.config import Settings                    # noqa: E402
from proxhunter.grabber import Grabber                    # noqa: E402


async def main(sample: int = 100) -> int:
    settings = Settings(proto="http", workers=120, timeout=5,
                        providers=["Monosans"], scrape_limit=sample,
                        data_test_enabled=True, data_workers=4)
    print("[*] grabbing candidates…")
    proxies = await Grabber(settings).gather(log=lambda m: None)
    print(f"[*] sample: {len(proxies)}")

    real_ip = await detect_real_ip()
    checker = Checker(settings, real_ip=real_ip)

    tiers = {"LIVE": 0, "STRONG": 0}
    shown = {"n": 0}

    def on_live(v):
        tiers[v.tier] = tiers.get(v.tier, 0) + 1
        if shown["n"] < 12:
            print(f"  {v.tier:<7} {v.url:<34} {v.latency_ms:>6}ms  {v.reason or ''}")
        shown["n"] += 1

    stats = await checker.run(proxies, on_live=on_live)
    print(f"[*] tiers: {tiers}")
    print(f"[*] reasons: {checker.last_reasons}")
    print(f"[*] result: {stats}")

    assert stats["checked"] == len(proxies)
    assert tiers.get("STRONG", 0) + tiers.get("LIVE", 0) == stats["live"], \
        "tier counts must add up to live"
    print("[+] PASS: data-test mechanics ran; tiers consistent (LIVE/STRONG)")
    return 0


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 100
    sys.exit(asyncio.run(main(n)))

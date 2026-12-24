# -*- coding: utf-8 -*-
"""Live verification: manual skip-to-phase2 (gold button backend path).

    .venv\\Scripts\\python.exe tests\\manual_skip_test.py

Runs Phase 1 with the Data Test enabled; once >= 3 LIVE are found it calls
controller.skip_to_phase2() (the exact path behind the gold button) and
verifies:
  * Phase 1 aborts (checked < total, no requeue),
  * Phase 2 runs on the LIVE found (STRONG upgrades fired via on_tier),
  * run() returns promptly with strong >= 1.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proxhunter.checker import Checker, detect_real_ip   # noqa: E402
from proxhunter.config import Settings                    # noqa: E402
from proxhunter.controller import Controller              # noqa: E402
from proxhunter.grabber import Grabber                    # noqa: E402


async def main(total: int = 40) -> int:
    settings = Settings(proto="http", workers=6, timeout=5,
                        providers=["Monosans"], scrape_limit=total,
                        data_test_enabled=True, data_workers=4)
    print("[*] grabbing candidates…")
    proxies = await Grabber(settings).gather(log=lambda m: None)
    print(f"[*] sample: {len(proxies)}")

    real_ip = await detect_real_ip()
    checker = Checker(settings, real_ip=real_ip)
    controller = Controller()
    live_n = {"n": 0}
    strong_n = {"n": 0}

    def on_live(v):
        live_n["n"] += 1

    def on_tier(v):
        strong_n["n"] += 1

    async def on_progress(done, live, t):
        pass

    print("[*] running Phase 1 (workers=6, data_test=on, data_workers=4)…")
    run_task = asyncio.ensure_future(checker.run(
        proxies, on_live=on_live, on_tier=on_tier, on_progress=on_progress,
        controller=controller))

    for _ in range(120):
        await asyncio.sleep(0.25)
        if live_n["n"] >= 3:
            break
    assert live_n["n"] >= 3, f"too few live before skip ({live_n['n']})"

    t_skip = asyncio.get_event_loop().time()
    controller.skip_to_phase2()
    print(f"[*] skip_to_phase2() called at live={live_n['n']}")

    result = await asyncio.wait_for(run_task, timeout=60)
    dt = asyncio.get_event_loop().time() - t_skip
    print(f"[*] returned {dt:.1f}s after skip: {result}")

    assert result["stopped_early"] is False      # skip is NOT a stop — it completed
    assert result["checked"] < len(proxies), "Phase 1 was not aborted"
    assert result["strong"] >= 1, "no STRONG upgrades after skip"
    assert strong_n["n"] == result["strong"]
    print("[+] PASS: skip-to-phase2 aborted Phase 1 and ran Data Test on the LIVE found")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

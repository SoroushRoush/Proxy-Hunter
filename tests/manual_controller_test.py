# -*- coding: utf-8 -*-
"""Step 4 live integration: pause really freezes workers, stop exits cleanly.

    py tests\\manual_controller_test.py

Flow: grab 40 socks5 candidates -> check with controller -> pause mid-run and
verify progress freezes -> resume -> stop early -> verify clean shutdown.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proxhunter.checker import Checker, detect_real_ip   # noqa: E402
from proxhunter.config import Settings                    # noqa: E402
from proxhunter.controller import PAUSED, Controller      # noqa: E402
from proxhunter.grabber import Grabber                    # noqa: E402

TOTAL = 40
WORKERS = 5


async def main() -> int:
    settings = Settings(proto="socks5", workers=WORKERS, timeout=3.0)
    print("[*] grabbing socks5 candidates…")
    proxies = (await Grabber(settings).gather(log=lambda m: None))[:TOTAL]
    print(f"[*] sample: {len(proxies)}")

    real_ip = await detect_real_ip()
    checker = Checker(settings, real_ip=real_ip)
    controller = Controller()
    done = {"n": 0}

    async def on_progress(d, live, total):
        done["n"] = d

    print(f"[*] running checker (workers={WORKERS}) with controller…")
    run_task = asyncio.ensure_future(
        checker.run(proxies, on_progress=on_progress, controller=controller)
    )

    # wait until at least 5 checks finished
    for _ in range(100):
        if done["n"] >= 5:
            break
        await asyncio.sleep(0.2)
    assert done["n"] >= 5, f"no progress before pause (done={done['n']})"

    # --- pause must freeze progress after in-flight checks drain ---
    controller.pause()
    assert controller.state == PAUSED
    print(f"[*] PAUSED at done={done['n']} — waiting for in-flight to drain…")

    async def wait_stable(stable_for: float, max_wait: float = 40) -> int:
        """Wait until the counter stops moving for `stable_for` seconds."""
        last, last_change = done["n"], asyncio.get_event_loop().time()
        while asyncio.get_event_loop().time() - last_change < max_wait:
            await asyncio.sleep(0.2)
            if done["n"] != last:
                last, last_change = done["n"], asyncio.get_event_loop().time()
            elif asyncio.get_event_loop().time() - last_change >= stable_for:
                return last
        return last

    # one in-flight check can take up to ~2*timeout (target + fallback) + judge margin
    stable_window = settings.timeout * 2 + 3.0
    frozen = await wait_stable(stable_for=stable_window)
    assert frozen < len(proxies), "all checks finished before pause took effect"
    print(f"[*] drained + frozen at {frozen} (stable window {stable_window:.1f}s)")
    # hard freeze assertion: nothing may move for another 2.5s
    await asyncio.sleep(2.5)
    assert done["n"] == frozen, (
        f"progress moved while paused! {frozen} -> {done['n']}")
    print(f"[*] frozen OK ({frozen} stable for 2.5s)")

    # --- resume must restart progress ---
    controller.resume()
    print("[*] resumed…")
    for _ in range(60):
        await asyncio.sleep(0.2)
        if done["n"] > frozen:
            break
    assert done["n"] > frozen, "no progress after resume!"
    print(f"[*] resumed OK ({frozen} -> {done['n']})")

    # --- stop must finish the run cleanly, early ---
    controller.stop()
    result = await asyncio.wait_for(run_task, timeout=30)
    assert result["stopped_early"] is True, result
    assert result["checked"] <= len(proxies)
    print(f"[*] stopped early OK: {result}")

    controller.state = "DONE"
    print("[+] PASS: pause/resume/stop all verified against live workers")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

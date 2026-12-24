# -*- coding: utf-8 -*-
"""End-to-end Phase 2 verification against a LOCAL mock HTTP server.

    .venv\\Scripts\\python.exe tests\\test_phase2_live.py [total]

The single mock aiohttp server plays THREE roles at once (hermetic — no
external network):
    * the plain-HTTP proxy each check tunnels through,
    * the Phase-1 target  (/trace  -> Cloudflare-style trace body),
    * the Phase-2 endpoints (/__down?bytes=N -> N bytes, POST /__up -> 200).

  Run A — automatic transition: Data Test on from START; after Phase 1
          completes, the p2 worker pool drains q2 -> ALL proxies STRONG,
          on_p2 progress (done/total) emitted after every transfer.
  Run B — manual skip_to_phase2() mid-Phase-1: remaining Phase-1 aborted,
          Phase 2 runs on the LIVE found so far.
"""
import asyncio
import faulthandler
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from aiohttp import web                                     # noqa: E402

import proxhunter.checker as checker_module                 # noqa: E402
from proxhunter.checker import Checker                     # noqa: E402
from proxhunter.config import Settings                     # noqa: E402
from proxhunter.controller import Controller               # noqa: E402
from proxhunter.grabber import Proxy                       # noqa: E402

_1MB = 1048576

faulthandler.dump_traceback_later(45, exit=False)


def _mock_app(trace_delay: float = 0.0):
    async def trace(request):
        if trace_delay:
            await asyncio.sleep(trace_delay)
        return web.Response(
            text="ip=203.0.113.7\nloc=DE\ntls=TLSv1.3\nh=mock\n")

    async def down(request):
        n = int(request.query.get("bytes", str(_1MB)))
        payload = bytes(range(256)) * ((n // 256) + 1)
        return web.Response(body=payload[:n], content_type="application/octet-stream")

    async def up(request):
        body = await request.read()
        return web.Response(text=f"received {len(body)}")

    app = web.Application()
    app.router.add_get("/trace", trace)
    app.router.add_get("/__down", down)
    app.router.add_post("/__up", up)
    return app


async def _run_phase(label: str, total: int, skip_after_live: int, mock_port: int,
                     workers: int = 6) -> dict:
    settings = Settings(
        proto="http", workers=workers, timeout=5,
        target=f"http://127.0.0.1:{mock_port}/trace",
        data_test_enabled=True, data_workers=4,
    )
    proxies = [Proxy("127.0.0.1", mock_port, "http") for _ in range(total)]

    checker = Checker(settings, real_ip="198.51.100.1")
    controller = Controller()
    live = {"n": 0}
    strong = {"n": 0}
    p2 = {"done": 0, "total": 0}

    def on_live(v):
        live["n"] += 1

    def on_tier(v):
        strong["n"] += 1

    def on_p2(done, t):
        p2["done"], p2["total"] = done, t

    run_task = asyncio.ensure_future(checker.run(
        proxies, on_live=on_live, on_tier=on_tier, on_p2=on_p2,
        on_progress=lambda d, l, t: None, controller=controller))

    if skip_after_live > 0:
        for _ in range(200):
            await asyncio.sleep(0.1)
            if live["n"] >= skip_after_live:
                break
        t_skip = asyncio.get_event_loop().time()
        controller.skip_to_phase2()
        print(f"  [{label}] skip called at live={live['n']}")

    stats = await asyncio.wait_for(run_task, timeout=240)
    note = ""
    if skip_after_live > 0:
        note = f" (returned {asyncio.get_event_loop().time() - t_skip:.1f}s after skip)"
    print(f"  [{label}] {stats}  strong_events={strong['n']}  p2={p2}{note}")
    return {"stats": stats, "strong_events": strong["n"], "p2": dict(p2),
            "live_final": live["n"]}


async def main(total: int = 20) -> int:
    runner = web.AppRunner(_mock_app(trace_delay=0.35))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    print(f"[*] mock server on 127.0.0.1:{port} (proxy + target + data endpoints)")

    # hermetic: point the Phase-2 endpoints at the LOCAL mock (not cloudflare)
    checker_module.DATA_DL_URL = f"http://127.0.0.1:{port}/__down?bytes={_1MB}"
    checker_module.DATA_UL_URL = f"http://127.0.0.1:{port}/__up"

    # ---- Run A: automatic Phase 1 -> Phase 2 ------------------------------
    a = await _run_phase("A auto", total, skip_after_live=0, mock_port=port)
    assert a["stats"]["live"] == total, f"not all LIVE: {a}"
    assert a["stats"]["strong"] == total, f"Phase 2 did not upgrade all: {a}"
    assert a["p2"]["done"] == total and a["p2"]["total"] == total, a
    print("  [A] PASS: automatic Phase1->Phase2, ALL upgraded to STRONG")

    # ---- Run B: manual skip mid-Phase-1 ------------------------------------
    b = await _run_phase("B skip", total, skip_after_live=3, mock_port=port, workers=2)
    assert b["stats"]["checked"] < total, f"skip did not abort Phase 1: {b}"
    assert b["stats"]["live"] >= 3, b
    assert b["stats"]["strong"] == b["stats"]["live"], \
        f"Phase 2 missing on the LIVE found: {b}"
    assert b["p2"]["done"] == b["stats"]["live"], b
    print("  [B] PASS: skip_to_phase2 ran Data Test on the LIVE found")

    await runner.cleanup()
    print("\nALL PASS (Phase 2 end-to-end: automatic transition + manual skip)")
    return 0


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    sys.exit(asyncio.run(main(n)))

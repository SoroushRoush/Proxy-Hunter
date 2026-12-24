# -*- coding: utf-8 -*-
"""Verify Phase 2 is SEQUENTIAL (UX: gold bar must fill during the data-test
phase, never during the blue check-progress phase).

    .venv\\Scripts\\python.exe tests\\test_sequential_p2.py

Assertions:
  * the FIRST on_p2 push reports done=0 (gold bar starts empty when Phase 1
    ends) with total == number of LIVE found,
  * several progressive pushes follow (the bar fills step by step),
  * the run still upgrades every LIVE proxy to STRONG.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from aiohttp import web                                     # noqa: E402

import proxhunter.checker as checker_module                 # noqa: E402
from proxhunter.checker import Checker                      # noqa: E402
from proxhunter.config import Settings                      # noqa: E402
from proxhunter.grabber import Proxy                        # noqa: E402

_1MB = 1048576
TOTAL = 24


async def main() -> int:
    async def trace(request):
        return web.Response(text="ip=203.0.113.7\nloc=DE\ntls=TLSv1.3\nh=mock\n")

    async def down(request):
        n = int(request.query.get("bytes", str(_1MB)))
        return web.Response(body=bytes(range(256)) * ((n // 256) + 1),
                            content_type="application/octet-stream")

    async def up(request):
        body = await request.read()
        return web.Response(text=f"received {len(body)}")

    app = web.Application()
    app.router.add_get("/trace", trace)
    app.router.add_get("/__down", down)
    app.router.add_post("/__up", up)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    print(f"[*] mock server on 127.0.0.1:{port}")

    checker_module.DATA_DL_URL = f"http://127.0.0.1:{port}/__down?bytes={_1MB}"
    checker_module.DATA_UL_URL = f"http://127.0.0.1:{port}/__up"

    settings = Settings(
        proto="http", workers=6, timeout=5,
        target=f"http://127.0.0.1:{port}/trace",
        data_test_enabled=True, data_workers=4,
    )
    proxies = [Proxy("127.0.0.1", port, "http") for _ in range(TOTAL)]
    checker = Checker(settings, real_ip="198.51.100.1")

    first_p2 = {"n": 0}

    def on_p2(done, total):
        if first_p2["n"] == 0:
            first_p2["done"] = done
            first_p2["total"] = total
        first_p2["n"] += 1

    stats = await asyncio.wait_for(
        checker.run(proxies, on_p2=on_p2), timeout=120)
    await runner.cleanup()

    print(f"[*] first on_p2: done={first_p2.get('done')} total={first_p2.get('total')} "
          f"pushes={first_p2['n']} | final strong={stats['strong']}/{stats['live']}")

    ok = (first_p2.get("done") == 0                      # gold bar starts EMPTY
          and first_p2.get("total") == TOTAL             # with the full Phase-2 total
          and first_p2["n"] >= TOTAL + 1                 # progressive pushes followed
          and stats["live"] == TOTAL
          and stats["strong"] == TOTAL)
    print("SEQUENTIAL-P2 PASS" if ok else "SEQUENTIAL-P2 FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

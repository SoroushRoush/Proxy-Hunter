# -*- coding: utf-8 -*-
"""Quality/ranking tests: compute_score, Phase-2 speed metrics,
and grabber rarity (sources_count).

    .venv\\Scripts\\python.exe tests\\test_quality.py
"""
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from aiohttp import web                                     # noqa: E402

import proxhunter.checker as checker_module                 # noqa: E402
from proxhunter.checker import Checker, Verdict, compute_score  # noqa: E402
from proxhunter.config import Settings                      # noqa: E402
from proxhunter.grabber import Grabber, Proxy               # noqa: E402

_1MB = 1048576


def _v(proto="socks5", anonymity="elite", latency=100, dl=0.0, ul=0.0,
       sources=1):
    p = Proxy("1.2.3.4", 1080, proto, sources_count=sources)
    return Verdict(proxy=p, live=True, tier="STRONG", latency_ms=latency,
                   anonymity=anonymity, dl_kbps=dl, ul_kbps=ul)


def test_score_ordering():
    fast_elite = _v(proto="socks5", anonymity="elite", latency=50,
                    dl=2000, ul=1000, sources=1)
    slow_bad = _v(proto="http", anonymity="transparent", latency=1500,
                  dl=100, ul=50, sources=5)
    s_fast = compute_score(fast_elite)
    s_slow = compute_score(slow_bad)
    assert s_fast > s_slow, (s_fast, s_slow)
    assert 0.0 <= s_slow < s_fast <= 100.0
    # top-of-range case (30 + 20 + 20 + 10 + 15 = 95 max)
    assert s_fast >= 90.0, s_fast
    # rarity adds points
    assert compute_score(_v(sources=1)) > compute_score(_v(sources=5))


def test_grabber_rarity_and_new_providers():
    g = Grabber(Settings())
    a1 = Proxy("1.2.3.4", 80, "http", source="FeedA")
    a2 = Proxy("1.2.3.4", 80, "http", source="FeedB")
    a3 = Proxy("1.2.3.4", 80, "http", source="FeedC")
    r1 = g._register(a1)
    assert r1 is not None and r1.sources_count == 1
    assert g._register(a2) is None          # duplicate, but records source
    assert g._register(a3) is None
    assert g.rarity_of(a1) == 3
    # distinct proxy stays rare
    b = g._register(Proxy("5.6.7.8", 80, "http", source="FeedA"))
    assert b is not None and g.rarity_of(b) == 1
    # new providers registered
    from proxhunter.grabber import FEEDS, PROVIDERS
    for name in ("ALIILAPRO", "Vann-Dev", "Anonym0usWork1221",
                 "openproxylist.xyz", "rdavydov", "ShiftyTR", "prxchk",
                 "spys.me", "proxylist.download"):
        assert name in PROVIDERS, name
        assert any(f.provider == name for f in FEEDS), name
    assert len(PROVIDERS) >= 26


def test_data_transfer_details_speed():
    """data_transfer_details returns non-zero speed metrics on a healthy mock."""
    async def run():
        async def down(request):
            n = int(request.query.get("bytes", str(_1MB)))
            return web.Response(body=bytes(range(256)) * ((n // 256) + 1),
                                content_type="application/octet-stream")

        async def up(request):
            body = await request.read()
            return web.Response(text=f"received {len(body)}")

        app = web.Application()
        app.router.add_get("/__down", down)
        app.router.add_post("/__up", up)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        saved = (checker_module.DATA_DL_URL, checker_module.DATA_UL_URL)
        checker_module.DATA_DL_URL = f"http://127.0.0.1:{port}/__down?bytes={_1MB}"
        checker_module.DATA_UL_URL = f"http://127.0.0.1:{port}/__up"
        try:
            checker = Checker(Settings(timeout=5))
            proxy = Proxy("127.0.0.1", port, "http")
            import aiohttp
            async with aiohttp.ClientSession(trust_env=False) as sess:
                ok, why, metrics = await checker.data_transfer_details(proxy, sess)
                assert ok is True, why
                assert metrics["dl_kbps"] > 0 and metrics["ul_kbps"] > 0, metrics
                assert metrics["dl_ms"] > 0 and metrics["ul_ms"] > 0, metrics
        finally:
            checker_module.DATA_DL_URL, checker_module.DATA_UL_URL = saved
            await runner.cleanup()
    asyncio.run(run())


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"  PASS {fn.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL {fn.__name__}: {e}")
        except Exception as e:
            failed += 1
            print(f"  FAIL {fn.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)

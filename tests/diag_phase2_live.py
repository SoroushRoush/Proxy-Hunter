# -*- coding: utf-8 -*-
"""LIVE Phase-2 diagnostic (real internet, real endpoints, real proxies).

    .venv\\Scripts\\python.exe tests\\diag_phase2_live.py

Step 1  DIRECT (no proxy): every configured endpoint candidate must return
        200 and move exactly 1MB down / 1MB up RIGHT NOW (status, bytes,
        elapsed, exact exceptions).
Step 2  REAL PROXIES: grab fresh proxies (Monosans + ProxyScrape, cap 80),
        phase-1 check them, then trace the full Phase-2 flow through the
        first LIVE ones: connect time, DL status/bytes/ms, UL status/ms,
        exact exception reasons, bytes-post vs chunked-post comparison, and
        the real data_transfer_test verdict.
"""
import asyncio
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import aiohttp                                            # noqa: E402

from proxhunter.checker import (                          # noqa: E402
    Checker, DATA_DL_BYTES, _DL_PRIMARY, _UL_PRIMARY, _DL_FALLBACK, _UL_FALLBACK,
)
from proxhunter.config import Settings                    # noqa: E402
from proxhunter.grabber import Grabber                    # noqa: E402

try:
    from aiohttp_socks import ProxyConnector              # noqa: E402
except ImportError:
    ProxyConnector = None

PAYLOAD = os.urandom(DATA_DL_BYTES)          # concrete 1MB, never a generator
CT = aiohttp.ClientTimeout(total=30, connect=8, sock_connect=8, sock_read=10)


def _ms(t0):
    return int((time.monotonic() - t0) * 1000)


async def timed_dl(sess, url, proxy=None):
    t0 = time.monotonic()
    try:
        kw = {"proxy": proxy} if proxy else {}
        async with sess.get(url, timeout=CT, **kw) as r:
            status = r.status
            received = 0
            async for chunk in r.content.iter_chunked(32768):
                received += len(chunk)
            ok = status == 200 and received >= DATA_DL_BYTES
            return {"ok": ok, "status": status, "bytes": received, "ms": _ms(t0),
                    "err": "" if ok else f"short_{received}" if status == 200 else f"http_{status}"}
    except Exception as e:
        return {"ok": False, "status": 0, "bytes": 0, "ms": _ms(t0),
                "err": f"{type(e).__name__}:{str(e)[:70]}"}


async def timed_ul(sess, url, proxy=None, chunked=False):
    t0 = time.monotonic()
    try:
        kw = {"proxy": proxy} if proxy else {}
        data = PAYLOAD
        if chunked:
            async def gen():
                for i in range(0, len(PAYLOAD), 32768):
                    yield PAYLOAD[i:i + 32768]
            data = gen()
        async with sess.post(url, data=data, timeout=CT, **kw) as r:
            status = r.status
            await r.read()
            ok = status == 200
            return {"ok": ok, "status": status, "bytes": DATA_DL_BYTES, "ms": _ms(t0),
                    "err": "" if ok else f"http_{status}"}
    except Exception as e:
        return {"ok": False, "status": 0, "bytes": 0, "ms": _ms(t0),
                "err": f"{type(e).__name__}:{str(e)[:70]}"}


async def step1_direct():
    print("=" * 74)
    print("STEP 1: DIRECT (no proxy) endpoint health probe")
    print("=" * 74)
    async with aiohttp.ClientSession(trust_env=False) as sess:
        rows = [("DL", "cloudflare", _DL_PRIMARY, False),
                ("DL", "thinkbroadband", _DL_FALLBACK, False),
                ("UL", "cloudflare", _UL_PRIMARY, False),
                ("UL", "cloudflare+chunked32k", _UL_PRIMARY, True),
                ("UL", "httpbin", _UL_FALLBACK, False)]
        all_ok = True
        for kind, name, url, chunked in rows:
            r = (await timed_ul(sess, url, chunked=chunked)) if kind == "UL" \
                else (await timed_dl(sess, url))
            all_ok &= r["ok"]
            print(f"  [{kind}] {name:24s} ok={r['ok']} status={r['status']} "
                  f"bytes={r['bytes']} ms={r['ms']} err={r['err']}")
    print(f"  DIRECT ALL-OK: {all_ok}")
    return all_ok


def _proxy_sess(proxy):
    if proxy.proto == "http":
        return None                                        # use proxy= kw
    return aiohttp.ClientSession(
        connector=ProxyConnector.from_url(proxy.url, rdns=True,
                                          force_close=True, enable_cleanup_closed=True),
        trust_env=False)


async def trace_proxy(checker, proxy, http_sess):
    print(f"\n  ---- {proxy.url} ({proxy.proto}) ----")
    owned = _proxy_sess(proxy)
    sess = http_sess if owned is None else owned
    kw_proxy = f"http://{proxy.hostport}" if proxy.proto == "http" else None
    try:
        t0 = time.monotonic()
        r = await timed_dl(sess, _DL_PRIMARY, proxy=kw_proxy)
        print(f"      DL  cloudflare     ok={r['ok']} status={r['status']} "
              f"bytes={r['bytes']} ms={r['ms']} err={r['err']}")
        if not r["ok"]:
            r2 = await timed_dl(sess, _DL_FALLBACK, proxy=kw_proxy)
            print(f"      DL  fallback      ok={r2['ok']} status={r2['status']} "
                  f"bytes={r2['bytes']} ms={r2['ms']} err={r2['err']}")
        r = await timed_ul(sess, _UL_PRIMARY, proxy=kw_proxy, chunked=False)
        print(f"      UL  cloudflare    ok={r['ok']} status={r['status']} "
              f"bytes=1048576 ms={r['ms']} err={r['err']}")
        r = await timed_ul(sess, _UL_PRIMARY, proxy=kw_proxy, chunked=True)
        print(f"      UL  cf+chunked32k ok={r['ok']} status={r['status']} "
              f"bytes=1048576 ms={r['ms']} err={r['err']}")
        print(f"      wall elapsed: {_ms(t0)}ms")
        ok, why = await checker.data_transfer_test(proxy, sess)
        print(f"      data_transfer_test -> ok={ok} reason={why or '-'}")
    finally:
        if owned is not None:
            try:
                await owned.close()
            except Exception:
                pass


async def step2_proxies():
    print("=" * 74)
    print("STEP 2: REAL PROXIES live trace (grab -> phase-1 -> Phase-2 trace)")
    print("=" * 74)
    gset = Settings(workers=60, timeout=6, providers=["Monosans", "ProxyScrape"],
                    scrape_limit=80)
    t0 = time.monotonic()
    proxies = await Grabber(gset).gather(log=lambda m: None)
    print(f"  grabbed {len(proxies)} unique proxies in {_ms(t0)}ms")
    if not proxies:
        print("  [!] no proxies grabbed — cannot run live trace")
        return

    checker = Checker(Settings(workers=30, timeout=6), real_ip="")
    sem = asyncio.Semaphore(30)

    async def phase1(p):
        async with sem:
            try:
                return p, await checker.check(p)
            except Exception:
                return p, None

    t0 = time.monotonic()
    results = await asyncio.gather(*[phase1(p) for p in proxies[:80]])
    live = [v.proxy for _, v in results if v is not None and v.live]
    print(f"  phase-1: {len(live)} LIVE of {min(80, len(proxies))} checked "
          f"in {_ms(t0)}ms")

    async with aiohttp.ClientSession(trust_env=False) as http_sess:
        for proxy in live[:3]:
            await trace_proxy(checker, proxy, http_sess)


async def main() -> int:
    direct_ok = await step1_direct()
    await step2_proxies()
    print("\nDIAGNOSTIC COMPLETE (direct endpoints "
          f"{'healthy' if direct_ok else 'UNHEALTHY — see Step 1 table'})")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

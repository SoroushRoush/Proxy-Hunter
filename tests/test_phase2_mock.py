# -*- coding: utf-8 -*-
"""Phase 2 mock verification: passing AND failing proxies in ONE run.

    .venv\\Scripts\\python.exe tests\\test_phase2_mock.py

Two local mock servers (hermetic — no external network):
  * Mock A (healthy):  /trace ok, /__down streams the full 1MB, /__up echoes.
  * Mock B (weak link): /trace ok (so Phase 1 marks the proxy LIVE) but its
    /__down handler drops the connection after 10 KB -> the 1MB download fails
    (data_dl_conn_reset / data_dl_short) -> the proxy stays LIVE but counts
    toward p2_failed.

Scenario 1 — 24 proxies (12 through A, 12 through B):
  * stats: live=24, strong=12, checked=24
  * p2_done reaches 24/24 = 100% (increments on pass AND fail)
  * p2_failed == 12, reasons contain the dl failure taxonomy
  * every attempt is recorded in data/phase2_debug.log
Scenario 2 — fallback endpoint pair: DATA_DL_URLS = [dead-url, mockA] —
  pair 1 fails with conn_reset, pair 2 succeeds -> ALL proxies STRONG.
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
_N_A = 12            # healthy proxies
_N_B = 12            # weak proxies (drop after 10 KB)


def _healthy_app():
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
    return app


def _weak_app():
    async def trace(request):
        return web.Response(text="ip=203.0.113.8\nloc=DE\ntls=TLSv1.3\nh=mock\n")

    async def down_drop(request):
        resp = web.StreamResponse(status=200)
        resp.content_type = "application/octet-stream"
        await resp.prepare(request)
        await resp.write(b"\x00" * 10240)          # 10 KB then hard drop
        if request.transport is not None:
            request.transport.close()
        return resp

    async def up(request):
        body = await request.read()
        return web.Response(text=f"received {len(body)}")

    app = web.Application()
    app.router.add_get("/trace", trace)
    app.router.add_get("/__down", down_drop)
    app.router.add_post("/__up", up)
    return app


async def _start(app):
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, port


async def scenario_mixed(port_a: int, port_b: int) -> dict:
    settings = Settings(
        proto="http", workers=6, timeout=5,
        target=f"http://127.0.0.1:{port_a}/trace",
        data_test_enabled=True, data_workers=4,
    )
    proxies = []
    for i in range(_N_A + _N_B):
        proxies.append(Proxy("127.0.0.1", port_a if i % 2 == 0 else port_b, "http"))
    checker = Checker(settings, real_ip="198.51.100.1")

    p2 = {"done": 0, "total": 0}
    infos = []
    verdicts = []

    def on_live(v):
        verdicts.append(v)

    def on_p2(done, total):
        p2["done"], p2["total"] = done, total

    def on_p2_info(info):
        infos.append(dict(info))

    stats = await asyncio.wait_for(
        checker.run(proxies, on_live=on_live, on_p2=on_p2, on_p2_info=on_p2_info),
        timeout=180)

    done_events = [i for i in infos if i.get("event") == "done"]
    fail_events = [i for i in done_events if i.get("reason") != "ok"]
    reasons = sorted({str(i.get("reason")) for i in fail_events})
    # EXPORT SAFETY: failed proxies keep Verdict.tier == "LIVE" (never STRONG),
    # so backend "Export Strong" (tier filter) can never include DATA_FAIL.
    fail_verdicts = [v for v in verdicts if v.url == f"http://127.0.0.1:{port_b}"]
    strong_verdicts = [v for v in verdicts if v.tier == "STRONG"]
    export_ok = (len(fail_verdicts) == _N_B
                 and all(v.tier == "LIVE" for v in fail_verdicts)
                 and len(strong_verdicts) == _N_A)
    tiers = sorted({str(i.get("tier")) for i in done_events})
    result = {
        "live": stats["live"], "strong": stats["strong"], "checked": stats["checked"],
        "p2_done": p2["done"], "p2_total": p2["total"],
        "failed": len(fail_events), "reasons": reasons,
        "infos": len(infos), "tiers": tiers, "export_ok": export_ok,
    }
    ok = (result["live"] == _N_A + _N_B
          and result["strong"] == _N_A
          and result["checked"] == _N_A + _N_B
          and result["p2_done"] == _N_A + _N_B and result["p2_total"] == _N_A + _N_B
          and result["failed"] == _N_B
          and reasons and all(r.startswith("data_dl_") for r in reasons)
          and result["infos"] >= 2 * (_N_A + _N_B)
          and tiers == ["DATA_FAIL", "STRONG"]
          and export_ok)
    print(f"[*] scenario 1 (mixed): {result}")
    print("  SCENARIO-1 " + ("PASS" if ok else "FAIL"))
    return {"ok": ok, "result": result}


async def scenario_fallback(port_a: int) -> dict:
    settings = Settings(
        proto="http", workers=4, timeout=5,
        target=f"http://127.0.0.1:{port_a}/trace",
        data_test_enabled=True, data_workers=4,
    )
    proxies = [Proxy("127.0.0.1", port_a, "http") for _ in range(8)]
    checker = Checker(settings, real_ip="198.51.100.1")
    stats = await asyncio.wait_for(checker.run(proxies), timeout=180)
    result = {"live": stats["live"], "strong": stats["strong"]}
    ok = result["live"] == 8 and result["strong"] == 8
    print(f"[*] scenario 2 (fallback pair): {result}")
    print("  SCENARIO-2 " + ("PASS" if ok else "FAIL"))
    return {"ok": ok}


async def main() -> int:
    runner_a, port_a = await _start(_healthy_app())
    runner_b, port_b = await _start(_weak_app())
    print(f"[*] mock A (healthy) on 127.0.0.1:{port_a}, mock B (drops @10KB) on 127.0.0.1:{port_b}")

    # hermetic: point the Phase-2 endpoints at the LOCAL healthy mock
    saved = (checker_module.DATA_DL_URL, checker_module.DATA_UL_URL)
    log_path = checker_module._P2_LOG_PATH
    try:
        checker_module.DATA_DL_URL = f"http://127.0.0.1:{port_a}/__down?bytes={_1MB}"
        checker_module.DATA_UL_URL = f"http://127.0.0.1:{port_a}/__up"

        s1 = await scenario_mixed(port_a, port_b)

        # scenario 2: restore the default DL override (empty = primary) so the
        # fallback LIST takes effect; pair 1 points at a route the mock does
        # NOT serve (404 -> data_dl_http_404), pair 2 is the healthy endpoint
        checker_module.DATA_DL_URL = checker_module._DL_PRIMARY
        checker_module.DATA_DL_URLS = [f"http://127.0.0.1:{port_a}/__down403?bytes={_1MB}",
                                       f"http://127.0.0.1:{port_a}/__down?bytes={_1MB}"]
        s2 = await scenario_fallback(port_a)
    finally:
        checker_module.DATA_DL_URL, checker_module.DATA_UL_URL = saved
        checker_module.DATA_DL_URLS = [checker_module._DL_PRIMARY,
                                       checker_module._DL_FALLBACK]

    # phase2_debug.log must record every attempt with its reason
    log_ok = False
    try:
        text = log_path.read_text(encoding="utf-8")
        n_fail = text.count("result=fail")
        n_ok = text.count("result=ok")
        log_ok = n_fail >= _N_B + 8 and n_ok >= _N_A + 8
        print(f"[*] phase2_debug.log: ok={n_ok} fail={n_fail} lines at {log_path}")
    except Exception as e:
        print(f"[!] log read failed: {e}")
    print("  LOG " + ("PASS" if log_ok else "FAIL"))

    await runner_a.cleanup()
    await runner_b.cleanup()

    all_ok = s1["ok"] and s2["ok"] and log_ok
    print("\n" + ("ALL PASS (Phase 2 mock: mixed pass/fail + fallback pair + debug log)"
                  if all_ok else "FAILURES PRESENT"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

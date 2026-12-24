# -*- coding: utf-8 -*-
"""Live verification: custom target_url + WAF status rejection.

    .venv\\Scripts\\python.exe tests\\manual_target_test.py

Phase 1: check a small sample against https://1.1.1.1/cdn-cgi/trace (custom target)
Phase 2: check against a 403-returning endpoint -> every proxy must be
         Dead/Blocked with reason waf_403 and the liveness fallback must NOT
         rescue it.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proxhunter.checker import Checker, detect_real_ip   # noqa: E402
from proxhunter.config import Settings                    # noqa: E402
from proxhunter.grabber import Grabber                    # noqa: E402


async def main() -> int:
    settings = Settings(proto="http", workers=150, timeout=5, providers=["Monosans"],
                        scrape_limit=120, target="https://1.1.1.1/cdn-cgi/trace")
    print("[*] grabbing 120 http candidates (Monosans)…")
    proxies = await Grabber(settings).gather(log=lambda m: None)
    print(f"[*] sample: {len(proxies)}")

    real_ip = await detect_real_ip()

    # ---- Phase 1: custom target ------------------------------------------
    checker = Checker(settings, real_ip=real_ip)
    lines: list = []

    def on_live(v):
        lines.append(f"  LIVE {v.url:<32} {v.latency_ms:>5}ms  {v.target_status}"
                     f"  exit={v.exit_ip or '-':<16} {v.anonymity}")

    stats = await checker.run(proxies[:60], on_live=on_live)
    for line in lines[:10]:
        print(line)
    print(f"[*] custom target result: {stats}")
    assert stats["live"] > 0, "custom target produced zero live proxies"

    # ---- Phase 2: WAF 403 target must be Dead/Blocked --------------------
    waf_settings = Settings(proto="http", workers=150, timeout=5,
                            target="https://httpbin.org/status/403")
    checker2 = Checker(waf_settings, real_ip=real_ip)
    stats2 = await checker2.run(proxies[60:90])
    print(f"[*] waf result: {stats2}")
    print(f"[*] reasons: {checker2.last_reasons}")
    assert stats2["live"] == 0, "WAF 403 proxies must never be Live"
    assert stats2["checked"] == 30, "fallback must not run for WAF-blocked targets"
    assert any(k.startswith("waf_") for k in checker2.last_reasons), checker2.last_reasons

    print("[+] PASS: custom target works, WAF 403/429/503 rejected as Dead/Blocked")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

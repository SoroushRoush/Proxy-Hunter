# -*- coding: utf-8 -*-
"""REAL-RUN pipeline verification: checker -> UiBridge.flusher -> evaluate_js.

Drives the EXACT Engine.run_config path the GUI uses with a FakeWindow that
captures every evaluate_js dispatch. Two real (non-mock) runs:

  Phase A — local file with known-live public HTTP proxies: proves the
            previously-broken tier dispatch chain (STRONG events).
  Phase B — online scrape (real weak proxies): most LIVE proxies fail the
            1MB test -> real DATA_FAIL events with reasons.

Invariants asserted in BOTH runs:
  * Phase 2 ran to completion: p2_done == p2_total,
  * EVERY completed attempt produced exactly ONE well-formed
    window.__nexusTierUpdate([url, latency, tier, reason, details?]) dispatch,
  * zero malformed payloads, zero new js_error lines in p2_trace.log.

Note: a loopback fail-proxy CANNOT be used here — parse_line rejects
bogon/private IPs by design (security filter), so 127.0.0.1 entries never
enter the run.

    .venv\\Scripts\\python.exe tests\\test_real_run_pipeline.py
"""
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

import desktop                                             # noqa: E402
from proxhunter.checker import _P2_TRACE_PATH              # noqa: E402
from proxhunter.config import Settings                    # noqa: E402
from proxhunter.grabber import Grabber                      # noqa: E402


class FakeWindow:
    """Captures every evaluate_js call the bridge would send to WebView2."""

    def __init__(self, store):
        self.calls = store

    def evaluate_js(self, js):
        self.calls.append(js)
        return None


def _arg(js: str, fn: str):
    prefix = f"window.{fn}("
    if js.startswith(prefix) and js.endswith(")"):
        try:
            return json.loads(js[len(prefix):-1])
        except Exception:
            return None
    return None


def _is_valid_tier_payload(p) -> bool:
    if not isinstance(p, list) or len(p) not in (4, 5):
        return False
    if p[2] not in ("STRONG", "DATA_FAIL"):
        return False
    if len(p) == 5 and not isinstance(p[4], dict):
        return False
    return True


def _run_summary(calls):
    tier_payloads = [p for p in (_arg(c, "__nexusTierUpdate") for c in calls)
                     if isinstance(p, list)]
    push_payloads = [p for p in (_arg(c, "__nexusPush") for c in calls)
                     if isinstance(p, dict)]
    p2_done = max((int(p.get("p2_done") or 0) for p in push_payloads), default=0)
    p2_total = max((int(p.get("p2_total") or 0) for p in push_payloads), default=0)
    strongs = [p for p in tier_payloads if _is_valid_tier_payload(p) and p[2] == "STRONG"]
    fails = [p for p in tier_payloads if _is_valid_tier_payload(p) and p[2] == "DATA_FAIL"]
    malformed = [p for p in tier_payloads if not _is_valid_tier_payload(p)]
    return {"p2_done": p2_done, "p2_total": p2_total, "strong": len(strongs),
            "fail": len(fails), "malformed": len(malformed),
            "tier": len(tier_payloads), "samples": (strongs[:1] + fails[:1])}


def _read_trace() -> str:
    try:
        return _P2_TRACE_PATH.read_text(encoding="utf-8")
    except Exception:
        return ""


async def run_one(engine, bridge, calls, cfg, label, slice_start):
    trace_before = len(_read_trace())
    t0 = time.monotonic()
    result = await asyncio.wait_for(
        asyncio.wrap_future(engine.submit(engine.run_config(cfg, bridge))),
        timeout=600)
    secs = time.monotonic() - t0
    await asyncio.sleep(0.6)              # let the flusher drain the last tick
    run_calls = calls[slice_start:]
    s = _run_summary(run_calls)
    trace_now = _read_trace()
    new_trace = trace_now[trace_before:] if len(trace_now) >= trace_before else trace_now
    errs = new_trace.count("js_error")
    print(f"\n[{label}] run_config {secs:.1f}s: total={result.get('total')} "
          f"live={result.get('live')} strong={result.get('strong')}")
    print(f"[{label}] p2={s['p2_done']}/{s['p2_total']} tier_events={s['tier']} "
          f"(STRONG={s['strong']} DATA_FAIL={s['fail']}) malformed={s['malformed']} "
          f"js_error_new={errs}")
    for p in s["samples"]:
        print(f"      {p}")
    complete = (s["p2_total"] > 0 and s["p2_done"] == s["p2_total"]
                and s["tier"] == s["p2_total"] and s["malformed"] == 0
                and errs == 0)
    return {"complete": complete, **s, "result": result}


async def main() -> int:
    engine = desktop.Engine()
    bridge = desktop.UiBridge()
    calls = []                            # ONE shared capture, ONE flusher
    engine.submit(bridge.flusher(FakeWindow(calls)))

    # ---- Phase A: freshly grabbed HTTP proxies fed via LOCAL file ----------
    fresh = await Grabber(Settings(
        proto="http", providers=["Monosans", "ProxyScrape"], scrape_limit=40
    )).gather(log=lambda m: None)
    local_file = ROOT / "data" / "realrun_proxies.txt"
    local_file.write_text("\n".join(p.url for p in fresh) + "\n", encoding="utf-8")
    cfg_a = {
        "protocols": ["http"], "threads": 40, "timeout": 6,
        "source": "local", "local_file_path": str(local_file),
        "target_url": "https://www.google.com/generate_204",
        "data_test_enabled": True, "data_workers": 4,
    }
    a = await run_one(engine, bridge, calls, cfg_a, "A local", 0)
    slice_b = len(calls)

    # ---- Phase B: real online scrape (weak proxies -> DATA_FAILs) ----------
    cfg_b = {
        "protocols": ["http"], "threads": 150, "timeout": 6,
        "selected_providers": None, "scrape_limit": 300,
        "target_url": "https://www.google.com/generate_204",
        "data_test_enabled": True, "data_workers": 4,
        "source": "online",
    }
    b = await run_one(engine, bridge, calls, cfg_b, "B online", slice_b)

    ok = a["complete"] and b["complete"]
    print(f"\nREAL-RUN-PIPELINE {'PASS' if ok else 'FAIL'} "
          f"(A: complete={a['complete']} strong_events={a['strong']} fail_events={a['fail']}; "
          f"B: complete={b['complete']} strong_events={b['strong']} data_fail_events={b['fail']})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

# -*- coding: utf-8 -*-
"""app: pipeline wiring — grab → check → real-time save, with P/S control.

    Grabber (feeds + local files) ──▶ Checker (semaphore-bounded workers,
    pause/resume/stop via Controller) ──▶ LiveWriter (aiofiles instant append)
                                       └▶ Hud (rich Live dashboard)
"""

from __future__ import annotations

import asyncio
import time
from typing import Optional

from .checker import Checker, detect_real_ip
from .config import Settings
from .controller import Controller
from .grabber import Grabber
from .ui import Hud, new_stats
from .writer import LiveWriter


def _log(console, msg: str) -> None:
    if console is not None:
        console.print(msg)
    else:
        import re
        print(re.sub(r"\[/?[a-z ]+\]", "", msg))


async def run_app(cfg: Settings, console=None) -> dict:
    controller = Controller()

    _log(console, "[bold cyan]ProxHunter[/bold cyan] [dim]starting…[/dim]")
    real_ip = await detect_real_ip()
    _log(console, f"[i] real IP: [bold]{real_ip or '?'}[/bold]  |  "
                  f"proto={cfg.proto}  threads/bots={cfg.workers}  timeout={cfg.timeout}s")

    # ---- 1) grab ------------------------------------------------------
    grabber = Grabber(cfg)
    proxies = await grabber.gather(log=lambda m: _log(console, f"[dim]{m}[/dim]"))
    if cfg.limit:
        proxies = proxies[:cfg.limit]
    if not proxies:
        _log(console, "[red]no proxies fetched — nothing to check[/red]")
        return {"total": 0, "checked": 0, "live": 0, "dead": 0, "stopped_early": False}
    _log(console, f"[i] checking [bold]{len(proxies)}[/bold] unique proxies "
                  f"(live results stream to [bold]{cfg.output_dir}[/bold] in real time; "
                  f"P = pause/resume, S = stop)")

    # ---- 2) check + real-time save -------------------------------------
    protocols = cfg.protocols
    writer = LiveWriter(cfg.output_dir, protocols, verbose=cfg.verbose)
    await writer.open()
    stats = new_stats(protocols)
    checker = Checker(cfg, real_ip=real_ip)
    hud = Hud(controller, stats, len(proxies), console=console)
    controller.start_listener()

    async def on_live(v):
        stats["live"] += 1
        stats["proto_live"][v.proxy.proto] = stats["proto_live"].get(v.proxy.proto, 0) + 1
        await writer.write_live(v)

    async def on_progress(done, live, total):
        stats["done"] = done
        stats["dead"] = done - live

    key_task = asyncio.create_task(controller.dispatch_keys())
    hud_task = asyncio.create_task(hud.serve())
    run_future = asyncio.ensure_future(
        checker.run(proxies, on_live=on_live, on_progress=on_progress,
                    on_dead=writer.write_dead if cfg.verbose else None,
                    controller=controller)
    )

    interrupted = False
    result: dict = {}
    try:
        result = await asyncio.shield(run_future)
    except (asyncio.CancelledError, KeyboardInterrupt):
        interrupted = True
        controller.stop()                       # workers drain via stop_event
        result = await run_future
        _log(console, "[yellow][i] stopped — files closed cleanly[/yellow]")

    key_task.cancel()
    hud_task.cancel()
    for t in (key_task, hud_task):
        try:
            await t
        except (asyncio.CancelledError, Exception):
            pass

    # ---- 3) summary ----------------------------------------------------
    controller.state = "STOPPING" if (result.get("stopped_early") or interrupted) else "DONE"
    elapsed = max(0.001, time.monotonic() - stats["started"])
    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "settings": {
            "proto": cfg.proto, "workers": cfg.workers, "timeout": cfg.timeout,
            "target": cfg.target, "limit": cfg.limit, "input_files": [str(p) for p in cfg.input_files],
        },
        "real_ip": real_ip,
        "grab": grabber.stats,
        "feed_report": grabber.feed_report,
        "result": result,
        "live_written": writer.counts,
        "failure_reasons": getattr(checker, "last_reasons", {}),
        "elapsed_s": round(elapsed, 1),
    }
    summary_path = await writer.write_summary(summary)
    await writer.close()

    # final report (after HUD is down)
    proto_summary = "  ".join(f"{p}: {writer.counts.get(p, 0)}" for p in protocols)
    _log(console, "")
    _log(console, "[bold cyan]════════ result ════════[/bold cyan]")
    _log(console, f"  checked  : [bold]{result.get('checked', 0)}[/bold] / {result.get('total', 0)}"
                 + ("   [yellow](stopped early)[/yellow]" if result.get("stopped_early") else ""))
    _log(console, f"  live     : [green]{result.get('live', 0)}[/green]  [dim]{proto_summary}[/dim]")
    _log(console, f"  dead     : [red]{result.get('dead', 0)}[/red]")
    if getattr(checker, "last_reasons", None):
        top = sorted(checker.last_reasons.items(), key=lambda kv: -kv[1])[:5]
        _log(console, "  top fail : " + ", ".join(f"{k}={v}" for k, v in top))
    failed_feeds = [(l, s) for l, s, _ in grabber.feed_report if s not in ("ok",)]
    if failed_feeds:
        _log(console, "  failed feeds: " + ", ".join(f"{l} ({s})" for l, s in failed_feeds))
    _log(console, f"  files    : [bold]{cfg.output_dir}[/bold]  "
                  f"(live_*.txt, summary.json → [dim]{summary_path.name}[/dim])")
    return result

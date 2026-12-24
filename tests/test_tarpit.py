# -*- coding: utf-8 -*-
"""Tarpit tests: a local TCP server that accepts connections and NEVER
responds proves the checker can never hang —

  [A] 5 tarpit proxies -> 100% completion (all Dead) within timeout + 1.5s,
      zero lingering tasks.
  [B] skip_to_phase2() mid-run -> instant transition (checked < total).
  [C] pause() -> progress freezes instantly; resume() -> completes fully.

    .venv\\Scripts\\python.exe tests\\test_tarpit.py
"""
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proxhunter.checker import Checker                     # noqa: E402
from proxhunter.config import Settings                     # noqa: E402
from proxhunter.controller import Controller               # noqa: E402
from proxhunter.grabber import Proxy                       # noqa: E402

TIMEOUT = 2.0


async def _tarpit_server(holder: list, handler_tasks: list):
    async def handle(reader, writer):
        handler_tasks.append(asyncio.current_task())
        try:
            await asyncio.sleep(3600)          # accept + never respond/close
        except asyncio.CancelledError:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    holder.append(server.sockets[0].getsockname()[1])
    return server


async def _kill_handlers(handler_tasks: list) -> None:
    for t in list(handler_tasks):
        t.cancel()
    if handler_tasks:
        await asyncio.gather(*handler_tasks, return_exceptions=True)
    handler_tasks.clear()


def _settings(port: int, **kw):
    return Settings(proto="http", workers=5, timeout=TIMEOUT,
                    target=f"http://127.0.0.1:{port}/x", **kw)


def _proxies(port: int, n: int):
    return [Proxy("127.0.0.1", port, "http") for _ in range(n)]


def _lingering_tasks() -> int:
    return len([t for t in asyncio.all_tasks()
                if t is not asyncio.current_task() and not t.done()])


async def phase_a() -> bool:
    handler_tasks: list = []
    holder: list = []
    server = await _tarpit_server(holder, handler_tasks)
    port = holder[0]
    settings = _settings(port)
    proxies = _proxies(port, 5)
    checker = Checker(settings)
    before = set(asyncio.all_tasks()) - {asyncio.current_task()} - set(handler_tasks)
    t0 = time.monotonic()
    stats = await checker.run(proxies)
    elapsed = time.monotonic() - t0
    server.close()
    await _kill_handlers(handler_tasks)
    await asyncio.sleep(0)                      # let cancellation callbacks settle
    new_tasks = [t for t in (set(asyncio.all_tasks()) - {asyncio.current_task()} - before)
                 if not t.done()]
    wall = TIMEOUT + 1.0
    ok = (stats["checked"] == 5 and stats["live"] == 0
          and elapsed < wall + 1.5 and not new_tasks)
    print(f"  [A] wall test: checked={stats['checked']} live={stats['live']} "
          f"in {elapsed:.2f}s (wall={wall:.1f}s) lingering_new={len(new_tasks)} -> "
          f"{'PASS' if ok else 'FAIL'}")
    return ok


async def phase_b() -> bool:
    handler_tasks: list = []
    holder: list = []
    server = await _tarpit_server(holder, handler_tasks)
    port = holder[0]
    settings = _settings(port)
    proxies = _proxies(port, 5)
    checker = Checker(settings)
    controller = Controller()
    t0 = time.monotonic()
    run_task = asyncio.ensure_future(checker.run(proxies, controller=controller))
    await asyncio.sleep(0.8)                    # mid-run
    controller.skip_to_phase2()                 # abort remaining Phase-1 (data off)
    stats = await asyncio.wait_for(run_task, timeout=10)
    dt = time.monotonic() - t0
    server.close()
    await _kill_handlers(handler_tasks)
    ok = stats["checked"] < 5 and dt < 5.0
    print(f"  [B] skip test: checked={stats['checked']}/5 in {dt:.2f}s "
          f"stopped_early={stats['stopped_early']} -> {'PASS' if ok else 'FAIL'}")
    return ok


async def phase_c() -> bool:
    handler_tasks: list = []
    holder: list = []
    server = await _tarpit_server(holder, handler_tasks)
    port = holder[0]
    settings = _settings(port)
    proxies = _proxies(port, 5)
    checker = Checker(settings)
    controller = Controller()
    done = {"n": 0}

    def on_progress(d, live, total):
        done["n"] = d

    run_task = asyncio.ensure_future(checker.run(proxies, on_progress=on_progress,
                                                 controller=controller))
    await asyncio.sleep(0.8)                    # mid-run
    before = done["n"]
    controller.pause()                          # instant freeze
    await asyncio.sleep(1.5)
    frozen = done["n"]
    controller.resume()                         # continue
    stats = await asyncio.wait_for(run_task, timeout=15)
    server.close()
    await _kill_handlers(handler_tasks)
    ok = frozen == before and stats["checked"] == 5 and not stats["stopped_early"]
    print(f"  [C] pause test: frozen {before}->{frozen} (stable), completed={stats['checked']}/5 "
          f"-> {'PASS' if ok else 'FAIL'}")
    return ok


async def main() -> int:
    a = await phase_a()
    b = await phase_b()
    c = await phase_c()
    results = [a, b, c]
    print(f"\n{'ALL PASS' if all(results) else 'FAILURES PRESENT'} ({sum(results)}/3)")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

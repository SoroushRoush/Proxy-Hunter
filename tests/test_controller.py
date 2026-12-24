# -*- coding: utf-8 -*-
"""Offline tests for the Controller state machine (asyncio-based).
pytest-compatible; also runnable directly:  py tests\\test_controller.py"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proxhunter.controller import PAUSED, RUNNING, STOPPING, Controller  # noqa: E402


def test_toggle_transitions():
    async def run():
        c = Controller()
        assert c.state == RUNNING
        c.pause()
        assert c.state == PAUSED and not c.resume_event.is_set()
        c.toggle()                       # resume
        assert c.state == RUNNING and c.resume_event.is_set()
        c.toggle()                       # pause again
        assert c.state == PAUSED
        c.stop()                         # stop while paused must wake the gate
        assert c.state == STOPPING and c.stop_event.is_set()
        assert c.resume_event.is_set()
    asyncio.run(run())


def test_stop_from_running():
    async def run():
        c = Controller()
        c.stop()
        assert c.state == STOPPING and c.stop_event.is_set()
    asyncio.run(run())


def test_gate_wakes_on_stop_while_paused():
    async def run():
        c = Controller()
        c.pause()
        gate_task = asyncio.ensure_future(c.gate())
        await asyncio.sleep(0.05)
        assert not gate_task.done(), "gate should be blocked while paused"
        c.stop()                         # must wake the gate, no deadlock
        await asyncio.wait_for(gate_task, timeout=2)
        assert gate_task.done()
    asyncio.run(run())


def test_gate_noop_while_running():
    async def run():
        c = Controller()
        await asyncio.wait_for(c.gate(), timeout=1)   # returns immediately
    asyncio.run(run())


def test_dispatch_keys():
    async def run():
        c = Controller()
        states = []
        c._keys.put_nowait("p")          # pause
        c._keys.put_nowait("p")          # resume
        c._keys.put_nowait("s")          # stop
        await c.dispatch_keys(on_change=states.append)
        assert states == [PAUSED, RUNNING, STOPPING]
        assert c.stop_event.is_set()
    asyncio.run(run())


def test_pause_time_accounting():
    async def run():
        c = Controller()
        c.pause()
        await asyncio.sleep(0.1)
        c.resume()
        assert c.total_paused_s >= 0.09
    asyncio.run(run())


def test_set_workers_clamping():
    c = Controller()
    assert c.target_workers is None and c.target_data_workers is None
    c.set_workers(workers=0, data_workers=99)
    assert c.target_workers == 1 and c.target_data_workers == 20
    c.set_workers(workers=5000, data_workers=0)
    assert c.target_workers == 1000 and c.target_data_workers == 1
    c.set_workers(workers=120)
    assert c.target_workers == 120 and c.target_data_workers == 1


def test_resize_workers_on_pause_resume():
    async def run():
        from proxhunter.checker import Checker, Verdict
        from proxhunter.config import Settings
        from proxhunter.grabber import Proxy

        c = Controller()
        checker = Checker(Settings(workers=6, timeout=3.0))
        proxies = [Proxy(f"23.1.0.{i + 1}", 8080, "http") for i in range(18)]

        phase = {"name": "init", "active": 0, "peak": {"init": 0, "down": 0, "up": 0}}

        async def fake_check(proxy, http_session=None, deadline=None):
            p = phase["name"]
            phase["active"] += 1
            if phase["active"] > phase["peak"][p]:
                phase["peak"][p] = phase["active"]
            try:
                await asyncio.sleep(0.12)
                return Verdict(proxy=proxy, live=False, reason="test")
            finally:
                phase["active"] -= 1

        checker.check = fake_check
        run_task = asyncio.ensure_future(checker.run(proxies, controller=c))

        # Let initial 6 workers saturate
        await asyncio.sleep(0.06)
        assert phase["peak"]["init"] == 6, phase["peak"]

        # Pause -> shrink to 2 -> resume
        c.pause()
        await asyncio.sleep(0.08)
        phase["name"] = "down"
        c.set_workers(workers=2, data_workers=1)
        c.resume()
        assert not c.pause_now.is_set(), "pause_now leaked set after resume!"
        await asyncio.sleep(0.28)
        assert phase["peak"]["down"] == 2, phase["peak"]

        # Pause -> grow to 5 -> resume (must rebuild connector cleanly too)
        c.pause()
        await asyncio.sleep(0.08)
        phase["name"] = "up"
        c.set_workers(workers=5, data_workers=3)
        c.resume()
        assert not c.pause_now.is_set(), "pause_now leaked set after second resume!"

        res = await asyncio.wait_for(run_task, timeout=5.0)
        assert res["checked"] == len(proxies), res
        assert phase["peak"]["up"] == 5, phase["peak"]
    asyncio.run(run())


def test_no_busy_spin_after_resume():
    """Regression test: pause_now must be cleared on resume so the supervisor
    loop does NOT busy-spin asyncio.wait() at 100% CPU starving all I/O."""
    async def run():
        from proxhunter.checker import Checker, Verdict
        from proxhunter.config import Settings
        from proxhunter.grabber import Proxy

        c = Controller()
        ch = Checker(Settings(workers=4, timeout=3.0))
        proxies = [Proxy(f"23.2.0.{i + 1}", 8080, "http") for i in range(10)]
        orig_wait = asyncio.wait
        stats = {"waits": 0, "armed": False}

        async def spy_wait(*a, **kw):
            if stats["armed"]:
                stats["waits"] += 1
            return await orig_wait(*a, **kw)

        async def fake_check(p, http_session=None, deadline=None):
            await asyncio.sleep(0.08)
            return Verdict(proxy=p, live=False, reason="t")

        ch.check = fake_check
        asyncio.wait = spy_wait
        try:
            t = asyncio.ensure_future(ch.run(proxies, controller=c))
            await asyncio.sleep(0.03)
            c.pause()
            await asyncio.sleep(0.05)
            c.resume()
            stats["armed"] = True
            await asyncio.wait_for(t, timeout=5.0)
        finally:
            asyncio.wait = orig_wait
        assert not c.pause_now.is_set(), "pause_now stayed set after resume"
        assert stats["waits"] < 40, f"supervisor busy-spun: {stats['waits']} waits!"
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
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)

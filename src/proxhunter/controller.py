# -*- coding: utf-8 -*-
"""Controller: Pause/Resume/Stop state machine with a keyboard listener.

Keys (Windows, single keypress, no admin needed):  P = pause/resume, S = stop.
POSIX fallback: type p<Enter> / s<Enter>.
Ctrl+C is caught by the app entry point and mapped to a graceful stop.

Workers call ``await controller.gate()`` between checks: it is a no-op while
running, blocks while paused, and wakes up immediately when stopped (so a stop
issued during a pause can never deadlock).
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from typing import Callable, Optional

RUNNING, PAUSED, STOPPING = "RUNNING", "PAUSED", "STOPPING"


class Controller:
    def __init__(self) -> None:
        self.resume_event = asyncio.Event()
        self.resume_event.set()                    # running by default
        self.stop_event = asyncio.Event()
        self.resume_now = asyncio.Event()          # one-shot wake for supervisors on resume
        self.pause_now = asyncio.Event()           # one-shot wake for supervisors on pause
        self.skip_phase1_event = asyncio.Event()   # set by skip_to_phase2()
        self.state = RUNNING
        self.paused_at: Optional[float] = None
        self.total_paused_s = 0.0
        self.target_workers: Optional[int] = None       # live resize applied on resume
        self.target_data_workers: Optional[int] = None
        self._thread: Optional[threading.Thread] = None
        self._keys: "asyncio.Queue[str]" = asyncio.Queue()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def set_workers(self, workers: Optional[int] = None,
                    data_workers: Optional[int] = None) -> None:
        """Update desired Phase-1 / Phase-2 worker counts; applied on next resume."""
        if workers is not None:
            self.target_workers = max(1, min(int(workers), 1000))
        if data_workers is not None:
            self.target_data_workers = max(1, min(int(data_workers), 20))

    def skip_to_phase2(self) -> None:
        """Abort remaining Phase-1 checks; Phase 2 runs on the LIVE found so far."""
        if self.state == RUNNING:
            self.skip_phase1_event.set()

    # ------------------------------------------------------------------
    # runner teardown hook (bounded worker-pool cancellation — spec #4)
    # ------------------------------------------------------------------
    def bind_runner_teardown(self, fn) -> None:
        """Register the runner's bounded teardown coroutine."""
        self._runner_teardown = fn

    async def teardown_run(self, timeout: float = 2.0) -> None:
        fn = getattr(self, "_runner_teardown", None)
        if fn is None:
            return
        try:
            await asyncio.wait_for(fn(), timeout=timeout)
        except Exception:
            pass    # teardown is best-effort by design; queues/workers are re-derived

    # ------------------------------------------------------------------
    # state transitions — called from the event-loop thread
    # ------------------------------------------------------------------
    def pause(self) -> None:
        if self.state == RUNNING:
            self.resume_event.clear()
            self.resume_now.clear()                 # prevent stale wake on pause
            self.pause_now.set()                   # wake paused supervisors instantly
            self.state = PAUSED
            self.paused_at = time.monotonic()

    def resume(self) -> None:
        if self.state == PAUSED:
            self.total_paused_s += time.monotonic() - (self.paused_at or time.monotonic())
            self.paused_at = None
            self.pause_now.clear()                 # prevent supervisor busy-spin!
            self.resume_event.set()
            self.resume_now.set()                  # wake paused supervisors instantly
            self.state = RUNNING

    def toggle(self) -> None:
        self.resume() if self.state == PAUSED else self.pause()

    def stop(self) -> None:
        if self.state != STOPPING:
            if self.state == PAUSED:
                self.resume()
            self.stop_event.set()
            self.state = STOPPING

    # ------------------------------------------------------------------
    # worker interface (used by Checker.run)
    # ------------------------------------------------------------------
    async def gate(self) -> None:
        if self.resume_event.is_set():
            return
        resume_wait = asyncio.ensure_future(self.resume_event.wait())
        stop_wait = asyncio.ensure_future(self.stop_event.wait())
        try:
            await asyncio.wait({resume_wait, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            resume_wait.cancel()
            stop_wait.cancel()

    # ------------------------------------------------------------------
    # keyboard listener
    # ------------------------------------------------------------------
    def start_listener(self) -> None:
        """Start the daemon key-listener thread (Windows msvcrt / POSIX stdin)."""
        self._loop = asyncio.get_running_loop()
        self._thread = threading.Thread(target=self._listen, daemon=True, name="proxhunter-keys")
        self._thread.start()

    def _listen(self) -> None:
        loop = self._loop
        assert loop is not None
        if os.name == "nt":
            import msvcrt

            while not self.stop_event.is_set():
                try:
                    if msvcrt.kbhit():
                        ch = msvcrt.getwch()
                        if ch == "\x03":                      # Ctrl+C read as a plain char
                            loop.call_soon_threadsafe(self._keys.put_nowait, "s")
                            continue
                        if ch and ch.isprintable() and ch.strip():
                            loop.call_soon_threadsafe(self._keys.put_nowait, ch.lower())
                except Exception:
                    pass
                time.sleep(0.05)
        else:
            while not self.stop_event.is_set():
                line = sys.stdin.readline()
                if not line:
                    break
                ch = line.strip()[:1].lower()
                if ch:
                    loop.call_soon_threadsafe(self._keys.put_nowait, ch)

    async def dispatch_keys(self, on_change: Optional[Callable[[str], None]] = None) -> None:
        """Consume key events and drive the state machine until stopped."""
        while not self.stop_event.is_set():
            try:
                key = await asyncio.wait_for(self._keys.get(), timeout=0.25)
            except asyncio.TimeoutError:
                continue
            if key == "p":
                self.toggle()
                if on_change:
                    on_change(self.state)
            elif key in ("s", "q"):
                self.stop()
                if on_change:
                    on_change(self.state)
                break

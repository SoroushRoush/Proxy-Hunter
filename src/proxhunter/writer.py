# -*- coding: utf-8 -*-
"""Real-time writer: append live proxies to per-protocol files the moment they
are confirmed live. aiofiles keeps disk I/O off the event loop.

Line format (unified, update #1):  protocol://IP:PORT   e.g. http://1.2.3.4:8080

Files (per run, truncated at start so runs never mix):
    output/live_http.txt      http://IP:PORT
    output/live_socks4.txt    socks4://IP:PORT
    output/live_socks5.txt    socks5://IP:PORT
    output/dead.txt           (only with --verbose)
    output/summary.json       written once at the end of a run
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Dict, List, Optional

import aiofiles  # type: ignore

from .checker import Verdict


class LiveWriter:
    def __init__(self, output_dir: Path, protocols: List[str], verbose: bool = False):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.protocols = list(protocols)
        self.verbose = verbose
        self.counts: Dict[str, int] = {p: 0 for p in self.protocols}
        self._live_paths = {p: self.output_dir / f"live_{p}.txt" for p in self.protocols}
        self._dead_path = self.output_dir / "dead.txt"
        self._live_handles: Dict[str, object] = {}
        self._dead_handle: Optional[object] = None
        self._lock = asyncio.Lock()

    @property
    def total_written(self) -> int:
        return sum(self.counts.values())

    # ------------------------------------------------------------------
    async def open(self) -> None:
        """Fresh run: truncate the in-scope files; handles stay open so every
        confirmed proxy is appended with a single non-blocking write."""
        for p in self.protocols:
            self._live_handles[p] = await aiofiles.open(self._live_paths[p], "w", encoding="utf-8")
        if self.verbose:
            self._dead_handle = await aiofiles.open(self._dead_path, "w", encoding="utf-8")

    async def write_live(self, verdict: Verdict) -> None:
        handle = self._live_handles.get(verdict.proxy.proto)
        if handle is None:
            return
        async with self._lock:
            await handle.write(verdict.url + "\n")
            self.counts[verdict.proxy.proto] = self.counts.get(verdict.proxy.proto, 0) + 1

    async def write_dead(self, verdict: Verdict) -> None:
        if self._dead_handle is None:
            return
        async with self._lock:
            await self._dead_handle.write(f"{verdict.url} {verdict.reason or 'dead'}\n")

    async def write_summary(self, data: dict) -> Path:
        path = self.output_dir / "summary.json"
        async with aiofiles.open(path, "w", encoding="utf-8") as f:
            await f.write(json.dumps(data, ensure_ascii=False, indent=2, default=str))
        return path

    async def close(self) -> None:
        """Graceful close — flushes and releases handles, no data corruption."""
        async with self._lock:
            for handle in self._live_handles.values():
                try:
                    await handle.close()
                except Exception:
                    pass
            self._live_handles.clear()
            if self._dead_handle is not None:
                try:
                    await self._dead_handle.close()
                except Exception:
                    pass
                self._dead_handle = None

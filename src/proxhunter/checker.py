# -*- coding: utf-8 -*-
"""Checker: protocol-aware async validators with bounded concurrency.

Routing:
    http   -> one shared ClientSession, per-request ``proxy=`` (CONNECT for https)
    socks4/5 -> per-proxy aiohttp_socks ProxyConnector session

Every check: primary target (Cloudflare trace -> exit IP + geo) with a
Google-204 liveness fallback, then an anonymity verdict from the exit-IP
comparison plus an optional header-echo judge (httpbin.org/get).

Results are streamed through callbacks (``on_live``, ``on_progress``) so the
real-time writer (Step 5) and the controller UI (Step 4) stay decoupled.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional, Tuple

import aiohttp

try:
    from aiohttp_socks import ProxyConnector
except ImportError:  # pragma: no cover
    ProxyConnector = None

from .config import JUDGE_URL, Settings
from .controller import PAUSED
from .grabber import Proxy

SUSPECT_HEADERS = (
    "via", "forwarded", "x-forwarded-for", "x-real-ip", "client-ip", "proxy-connection",
)

# Target responses that mean "WAF blocked us" — the proxy is Dead/Blocked,
# never Live, regardless of the liveness fallback.
WAF_BLOCK_STATUSES = {403, 429, 503}


def _granular(total: float) -> aiohttp.ClientTimeout:
    """Spec-mandated granular timeouts — tarpits cannot trickle bytes to stay
    alive: total/connect/sock_connect/sock_read are all bounded."""
    t = max(0.5, float(total))
    return aiohttp.ClientTimeout(
        total=t,
        connect=t * 0.6,
        sock_connect=t * 0.6,
        sock_read=t * 0.6,
    )

# Phase 2 (optional, LIVE-only): real 1MB transfer over the proxy tunnel.
_DL_PRIMARY = "https://speed.cloudflare.com/__down?bytes=1048576"
_UL_PRIMARY = "https://speed.cloudflare.com/__up"
# Secondary endpoint pair — Cloudflare occasionally blocks proxy exit IPs.
# LIVE EVIDENCE 2026-11-22: ipv4.download.thinkbroadband.com/1MB.zip now
# returns 403 (356-byte block page); cachefly serves exactly 1048576 bytes
# in ~550ms direct, and httpbin.org/post accepts a 1MB POST in ~5s.
_DL_FALLBACK = "http://cachefly.cachefly.net/1mb.test"
_UL_FALLBACK = "https://httpbin.org/post"
DATA_DL_URL = _DL_PRIMARY          # legacy single-URL override hook (tests)
DATA_UL_URL = _UL_PRIMARY
DATA_DL_URLS = [_DL_PRIMARY, _DL_FALLBACK]
DATA_UL_URLS = [_UL_PRIMARY, _UL_FALLBACK]
DATA_DL_BYTES = 1048576
DATA_TIMEOUT_S = 30.0          # generous per-transfer budget
# HARD Phase-2 wall (user spec): every per-proxy Phase-2 lifecycle — all
# endpoint-pair attempts, connect, DL, UL, teardown — is bounded by this
# deadline, and EVERY completed attempt (pass or fail or wall-exceeded) is
# accounted into p2["done"] so the gold bar can never freeze at 1/8.
P2_WALL_S = 70.0
_DATA_UL_PAYLOAD = os.urandom(DATA_DL_BYTES)   # incompressible — true 1MB on the wire


def _p2_timeout(stage_budget: float) -> aiohttp.ClientTimeout:
    """Granular Phase-2 stage timeout (user spec: connect=8s, sock_read=10s),
    capped by the remaining share of the hard wall."""
    t = max(3.0, float(stage_budget))
    c = min(8.0, t * 0.5)
    return aiohttp.ClientTimeout(total=t, connect=c, sock_connect=c,
                                 sock_read=min(10.0, t * 0.5))

# Rolling Phase-2 debug log — every attempt + failure reason lands here so
# silent network errors (conn resets, WAF blocks, short bodies) are visible.
_APP_BASE = (Path(sys.executable).resolve().parent
             if getattr(sys, "frozen", False)
             else Path(__file__).resolve().parents[2])
_P2_LOG_PATH = _APP_BASE / "data" / "phase2_debug.log"
_P2_LOG_MAX_BYTES = 512 * 1024
# Rolling Phase-2 PIPELINE trace — enqueued/started/finished/js_dispatched
# steps across checker.py AND desktop.pyw, so under pythonw (no stderr)
# nothing in the Phase-2 -> UI chain can fail silently.
_P2_TRACE_PATH = _APP_BASE / "data" / "p2_trace.log"


def _p2_log(msg: str) -> None:
    """Append one Phase-2 telemetry line; rotates past ~512KB; never raises."""
    try:
        _P2_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if _P2_LOG_PATH.exists() and _P2_LOG_PATH.stat().st_size > _P2_LOG_MAX_BYTES:
            _P2_LOG_PATH.replace(_P2_LOG_PATH.with_suffix(".log.1"))
        with open(_P2_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}\n")
    except Exception:
        pass                                    # logging must never break the check


def p2_trace(msg: str) -> None:
    """Append one pipeline-trace line to data/p2_trace.log; never raises."""
    try:
        _P2_TRACE_PATH.parent.mkdir(parents=True, exist_ok=True)
        if _P2_TRACE_PATH.exists() and _P2_TRACE_PATH.stat().st_size > _P2_LOG_MAX_BYTES:
            _P2_TRACE_PATH.replace(_P2_TRACE_PATH.with_suffix(".log.1"))
        with open(_P2_TRACE_PATH, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}\n")
    except Exception:
        pass


def _conn_reason(e: Exception) -> str:
    """Compact failure taxonomy for Phase-2 network errors."""
    name = type(e).__name__
    if isinstance(e, asyncio.TimeoutError):
        return "timeout"
    if name in ("ProxyError", "ProxyConnectionError"):
        return "proxy_error"
    if name == "ProxyTimeoutError":
        return "proxy_timeout"
    if name in ("ServerDisconnectedError", "ClientPayloadError",
                "ClientConnectionError", "ClientConnectorError",
                "ConnectionResetError", "ClientOSError"):
        return "conn_reset"
    return name


def is_waf_blocked(status: int) -> bool:
    return status in WAF_BLOCK_STATUSES


def is_target_success(status: int) -> bool:
    return 200 <= status < 300

ON_LIVE = Callable[["Verdict"], Optional[Awaitable[None]]]
ON_PROGRESS = Callable[[int, int, int], Optional[Awaitable[None]]]


@dataclass(slots=True)
class Verdict:
    proxy: Proxy
    live: bool
    tier: str = "LIVE"             # LIVE | STRONG (STRONG = passed 1MB DL/UL)
    latency_ms: int = 0
    target_status: int = 0         # HTTP status returned by the check target
    exit_ip: str = ""
    country: str = ""
    colo: str = ""
    tls: str = ""
    anonymity: str = "unknown"     # elite | anonymous | transparent | unknown
    reason: str = ""               # failure reason for dead proxies
    # Quality metrics (best-proxy ranking):
    score: float = 0.0             # 0..100 composite quality score
    dl_ms: int = 0                 # Phase-2 1MB download duration
    ul_ms: int = 0                 # Phase-2 1MB upload duration
    dl_kbps: float = 0.0           # Phase-2 download speed KB/s
    ul_kbps: float = 0.0           # Phase-2 upload speed KB/s
    checked_at: float = field(default_factory=time.time)

    @property
    def url(self) -> str:
        return self.proxy.url      # canonical protocol://IP:PORT


# ---- Quality score (0..95): higher means a better proxy for real data work
#   speed      0..30  (DL up to 15, UL up to 15 — relative to 2 MB/s and 1 MB/s)
#   latency    0..20  (Phase-1 check latency: <=100ms -> 20, 2s -> 0)
#   anonymity  0..20  (elite 20, anonymous 12, transparent 0)
#   protocol   0..10  (socks5 10 — remote DNS, socks4 5, http 3)
#   rarity     0..15  (sources_count 1 -> 15, 2 -> 8, 3 -> 4, >=4 -> 0)
def compute_score(v: "Verdict") -> float:
    s = 0.0
    if v.dl_kbps > 0:
        s += 15.0 * min(1.0, v.dl_kbps / 2048.0)
    if v.ul_kbps > 0:
        s += 15.0 * min(1.0, v.ul_kbps / 1024.0)
    if v.latency_ms > 0:
        s += 20.0 * max(0.0, 1.0 - min(1.0, v.latency_ms / 2000.0))
    else:
        s += 4.0
    s += {"elite": 20.0, "anonymous": 12.0, "transparent": 0.0}.get(v.anonymity, 5.0)
    s += {"socks5": 10.0, "socks4": 5.0, "http": 3.0}.get(v.proxy.proto, 3.0)
    sc = int(getattr(v.proxy, "sources_count", 1) or 1)
    s += 15.0 if sc <= 1 else 8.0 if sc == 2 else 4.0 if sc == 3 else 0.0
    return round(min(100.0, s), 1)


def parse_trace(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip()
    return out


def classify_anonymity(exit_ip: str, real_ip: str, judge_headers: Optional[Dict[str, str]]) -> str:
    """elite: nothing leaked; anonymous: proxy headers, no real IP; transparent: real IP leaked."""
    real_leaked = False
    flags = []
    if judge_headers:
        lower = {k.lower(): v for k, v in judge_headers.items()}
        flags = [h for h in SUSPECT_HEADERS if h in lower]
        if real_ip:
            for h in ("x-forwarded-for", "client-ip", "x-real-ip", "forwarded"):
                if real_ip in lower.get(h, ""):
                    real_leaked = True
                    break
    if real_leaked or (real_ip and exit_ip and exit_ip == real_ip):
        return "transparent"
    if flags:
        return "anonymous"
    return "elite"


async def detect_real_ip(timeout: float = 6.0) -> str:
    """The caller's own public IP (direct, no proxy) for anonymity comparison."""
    for url, kind in (("https://1.1.1.1/cdn-cgi/trace", "trace"),
                      ("https://api.ipify.org?format=json", "json")):
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=timeout), trust_env=False,
            ) as sess:
                async with sess.get(url) as resp:
                    if resp.status != 200:
                        continue
                    text = await resp.text()
            if kind == "trace":
                ip = parse_trace(text).get("ip", "")
            else:
                ip = str(json.loads(text).get("ip", ""))
            if ip:
                return ip.strip()
        except Exception:
            continue
    return ""


async def _maybe_await(fn, *args) -> None:
    if fn is None:
        return
    res = fn(*args)
    if inspect.isawaitable(res):
        await res


class Checker:
    def __init__(self, settings: Settings, real_ip: str = ""):
        self.settings = settings
        self.real_ip = real_ip
        if ProxyConnector is None:
            raise RuntimeError("aiohttp-socks is required for SOCKS checks")

    # ------------------------------------------------------------------
    async def data_transfer_test(self, proxy: Proxy, sess: aiohttp.ClientSession,
                                 deadline: Optional[float] = None) -> Tuple[bool, str]:
        """Phase 2: stream a full 1MB download + POST a full 1MB upload through
        the proxy. Speed does not matter — the transfer must COMPLETE without
        dropping or stalling. The primary endpoint pair is tried first; on
        failure the secondary pair is used (Cloudflare sometimes blocks proxy
        exits). The whole lifecycle is bounded by the HARD wall deadline (all
        pair/stage budgets are carved out of it), so a stalling proxy can
        never freeze the queue. Returns (ok, failure_reason). Every attempt
        lands in phase2_debug.log."""
        ok, why, _metrics = await self.data_transfer_details(proxy, sess, deadline)
        return ok, why

    async def data_transfer_details(
        self, proxy: Proxy, sess: aiohttp.ClientSession,
        deadline: Optional[float] = None,
    ) -> Tuple[bool, str, Dict[str, float]]:
        """Same as data_transfer_test but ALSO returns speed metrics:
        {"dl_ms": int, "ul_ms": int, "dl_kbps": float, "ul_kbps": float}."""
        proxy_kw = {"proxy": f"http://{proxy.hostport}"} if proxy.proto == "http" else {}
        dl_urls = [DATA_DL_URL] if DATA_DL_URL != _DL_PRIMARY else list(DATA_DL_URLS)
        ul_urls = [DATA_UL_URL] if DATA_UL_URL != _UL_PRIMARY else list(DATA_UL_URLS)
        n_pairs = max(len(dl_urls), len(ul_urls))
        if deadline is None:
            deadline = time.monotonic() + P2_WALL_S
        remaining = deadline - time.monotonic()
        stage_budget = max(3.0, (remaining - 2.0) / n_pairs)
        last_reason = ""
        for i in range(n_pairs):
            if time.monotonic() >= deadline - 3.0:
                _p2_log(f"[p2] {proxy.url} pair={i + 1} result=fail reason=p2_wall_exhausted")
                return False, last_reason or "p2_wall_exhausted", {}
            dl_url = dl_urls[i] if i < len(dl_urls) else dl_urls[-1]
            ul_url = ul_urls[i] if i < len(ul_urls) else ul_urls[-1]
            pair_t0 = time.monotonic()
            ok, reason, metrics = await self._data_pair(
                proxy, sess, proxy_kw, dl_url, ul_url, stage_budget, deadline)
            _p2_log(f"[p2] {proxy.url} pair={i + 1} result={'ok' if ok else 'fail'} "
                    f"reason={reason or '-'} ms={int((time.monotonic() - pair_t0) * 1000)}"
                    + (f" dl_kbps={metrics.get('dl_kbps', 0):.0f} ul_kbps={metrics.get('ul_kbps', 0):.0f}"
                       if ok else ""))
            if ok:
                return True, "", metrics
            last_reason = reason
        return False, last_reason, {}

    async def _data_pair(self, proxy: Proxy, sess: aiohttp.ClientSession,
                         proxy_kw: Dict[str, str], dl_url: str, ul_url: str,
                         stage_budget: float, deadline: float
                         ) -> Tuple[bool, str, Dict[str, float]]:
        """One (download, upload) endpoint pair attempt. Both stages draw from
        the shared wall deadline (never past it); the upload posts the full
        incompressible payload as concrete bytes (Content-Length exact — LIVE
        evidence 2026-11-22: aiohttp rejects sync-generator payloads, and
        chunked TE buys nothing for an in-memory 1MB blob); the download is
        streamed and must deliver DATA_DL_BYTES. Returns (ok, reason, metrics)."""

        def stage_total() -> float:
            return max(3.0, min(stage_budget, deadline - time.monotonic()))

        # ---- 1MB download (streamed, must receive the full payload) ----
        dl_t0 = time.monotonic()
        try:
            async with sess.get(
                dl_url, **proxy_kw, timeout=_p2_timeout(stage_total()),
            ) as resp:
                if resp.status in WAF_BLOCK_STATUSES:
                    return False, f"data_dl_waf_{resp.status}", {}
                if resp.status != 200:
                    return False, f"data_dl_http_{resp.status}", {}
                received = 0
                async for chunk in resp.content.iter_chunked(32768):
                    received += len(chunk)
                if received < DATA_DL_BYTES:
                    return False, f"data_dl_short ({received})", {}
        except asyncio.CancelledError:
            raise
        except Exception as e:
            return False, f"data_dl_{_conn_reason(e)}", {}
        dl_ms = max(1, int((time.monotonic() - dl_t0) * 1000))

        if time.monotonic() >= deadline - 3.0:
            return False, "p2_wall_exhausted", {}

        # ---- 1MB upload (full incompressible payload, concrete bytes) ----
        ul_t0 = time.monotonic()
        try:
            async with sess.post(
                ul_url, data=_DATA_UL_PAYLOAD, **proxy_kw,
                timeout=_p2_timeout(stage_total()),
            ) as resp:
                if resp.status in WAF_BLOCK_STATUSES:
                    return False, f"data_ul_waf_{resp.status}", {}
                if resp.status != 200:
                    return False, f"data_ul_http_{resp.status}", {}
        except asyncio.CancelledError:
            raise
        except Exception as e:
            return False, f"data_ul_{_conn_reason(e)}", {}
        ul_ms = max(1, int((time.monotonic() - ul_t0) * 1000))

        kb = DATA_DL_BYTES / 1024.0
        metrics = {
            "dl_ms": dl_ms, "ul_ms": ul_ms,
            "dl_kbps": round(kb / (dl_ms / 1000.0), 1),
            "ul_kbps": round(kb / (ul_ms / 1000.0), 1),
        }
        return True, "", metrics

    async def _judge(self, sess: aiohttp.ClientSession, proxy: Proxy) -> Optional[Dict[str, str]]:
        """Header-echo judge through the proxy; returns response headers as seen upstream."""
        kw = {"proxy": f"http://{proxy.hostport}"} if proxy.proto == "http" else {}
        try:
            async with sess.get(
                JUDGE_URL, **kw, timeout=aiohttp.ClientTimeout(total=self.settings.timeout + 2),
            ) as resp:
                if resp.status != 200:
                    return None
                data = json.loads(await resp.text())
                headers = data.get("headers") or {}
                return {str(k): str(v) for k, v in headers.items()} or None
        except Exception:
            return None

    async def check(self, proxy: Proxy, http_session: Optional[aiohttp.ClientSession] = None,
                    deadline: Optional[float] = None) -> Verdict:
        cfg = self.settings
        # Deadline-aware: the strict Phase-1 wall (timeout + 1.0) is enforced by
        # the caller via wait_for; the fallback/judge stages only run while
        # wall-time remains, so a tarpit primary can never consume everything.
        deadline = (deadline if deadline is not None
                    else time.monotonic() + cfg.timeout + 1.0)

        def remaining() -> float:
            return deadline - time.monotonic()

        v = Verdict(proxy=proxy, live=False)
        proxy_kw = {"proxy": f"http://{proxy.hostport}"} if proxy.proto == "http" else {}

        owned = False
        if proxy.proto == "http":
            sess = http_session
            if sess is None:
                sess = aiohttp.ClientSession(trust_env=False)
                owned = True
        else:
            sess = aiohttp.ClientSession(
                connector=ProxyConnector.from_url(proxy.url, rdns=True,
                                                  force_close=True,
                                                  enable_cleanup_closed=True),
                trust_env=False,
            )
            owned = True

        try:
            # 1) primary target: the user-selected URL (trace endpoints also
            #    yield exit IP + geo in the same hit)
            waf_blocked = False
            try:
                t0 = time.perf_counter()
                async with sess.get(
                    cfg.target, **proxy_kw,
                    timeout=_granular(min(cfg.timeout, max(1.0, remaining()))),
                    allow_redirects=False,
                ) as resp:
                    ms = int((time.perf_counter() - t0) * 1000)
                    v.target_status = resp.status
                    if is_waf_blocked(resp.status):
                        # WAF block: Dead/Blocked — never fall back to liveness
                        v.reason = f"waf_{resp.status}"
                        waf_blocked = True
                    elif is_target_success(resp.status):
                        v.live = True
                        v.latency_ms = ms
                        kv = parse_trace(await resp.text())
                        if "ip" in kv:
                            v.exit_ip = kv.get("ip", "")
                            v.country = kv.get("loc", "")
                            v.colo = kv.get("colo", "")
                            v.tls = kv.get("tls", "")
                    else:
                        v.reason = f"http_{resp.status}"
            except Exception as e:
                v.reason = type(e).__name__

            # 2) liveness fallback: Google 204 (rejects captive portals).
            #    Skipped when the selected target WAF-blocked us — spec: those
            #    statuses are Dead/Blocked rather than Live — or when the wall
            #    has nearly expired.
            if not v.live and not waf_blocked and remaining() > 0.8:
                try:
                    t0 = time.perf_counter()
                    async with sess.get(
                        cfg.fallback_target, **proxy_kw,
                        timeout=_granular(min(cfg.timeout, max(0.5, remaining()))),
                        allow_redirects=False,
                    ) as resp:
                        ms = int((time.perf_counter() - t0) * 1000)
                        v.target_status = resp.status
                        if resp.status == 204:
                            v.live = True
                            v.latency_ms = ms
                            v.reason = ""
                except Exception as e:
                    v.reason = v.reason or type(e).__name__

            # 3) anonymity verdict (skipped when the wall is nearly exhausted)
            if v.live and remaining() > 0.5:
                headers = await self._judge(sess, proxy)
                v.anonymity = classify_anonymity(v.exit_ip, self.real_ip, headers)
                if not v.exit_ip:
                    v.reason = "no_exit_ip"
        finally:
            if owned:
                await sess.close()
        return v

    # ------------------------------------------------------------------
    async def run(
        self, proxies: List[Proxy], *,
        on_live: Optional[ON_LIVE] = None,
        on_progress: Optional[ON_PROGRESS] = None,
        on_dead: Optional[ON_LIVE] = None,
        on_tier: Optional[ON_LIVE] = None,
        on_p2: Optional[Callable[[int, int], None]] = None,
        on_p2_info: Optional[Callable[[Dict[str, object]], None]] = None,
        controller=None,
    ) -> Dict[str, int]:
        """Check all proxies with bounded concurrency; stream results via callbacks.

        Fixed-size worker pools over ``asyncio.Queue`` (spec):
          * Phase 1 — exactly ``settings.workers`` persistent workers pull from
            ``q1``; every check is wrapped in a STRICT hard wall of
            ``timeout + 1.0`` seconds around the ENTIRE lifecycle (connector,
            handshake, request, body read, teardown) with granular aiohttp
            timeouts and ``force_close`` connectors — tarpit proxies can never
            stall the batch, and the progress counter reaches 100% by
            construction (every pulled item is accounted in a ``finally:``).
          * Phase 2 (optional, LIVE-only, SEQUENTIAL) — spawns only after
            Phase 1 completes; ``data_workers`` dedicated workers then drain
            ``q2`` (the LIVE found) through the 1MB DL/UL transfer -> STRONG
            tier, so the UI's gold bar fills visibly during the data-test
            phase. LIVE finds queue into ``q2`` while Phase 1 runs.
          * PAUSE cancels the worker pools instantly (in-flight items are
            requeued for resume); STOP drains the queues and cancels workers
            with a bounded teardown; ``skip_to_phase2`` aborts the remaining
            Phase-1 items and lets Phase 2 drain on the LIVE found.
        """
        cfg = self.settings
        total = len(proxies)
        acc = {"done": 0, "live": 0, "strong": 0}
        strong = {"n": 0}
        reasons: Dict[str, int] = {}
        inflight = {"p1": 0, "p2": 0}
        data_queued = {"n": 0}
        data_done = {"n": 0}
        p2 = {"done": 0, "total": 0}
        p2_failed = {"n": 0}        # Phase-2 attempts that failed the 1MB test

        data_enabled = bool(getattr(cfg, "data_test_enabled", False))
        data_max = max(1, min(int(getattr(cfg, "data_workers", 2) or 2), 20))
        max_p1_workers = max(1, min(int(cfg.workers), 1000))
        # STRICT per-proxy wall (spec: settings.timeout + 1.0) around the ENTIRE
        # lifecycle — impossible to stall the batch on a single proxy.
        phase1_wall = max(2.0, float(cfg.timeout) + 1.0)

        def data_on() -> bool:
            """Phase 2 runs when enabled at START (controller.data_test_on is
            initialized from settings.data_test_enabled at run launch)."""
            if data_enabled:
                return True
            return bool(controller is not None
                        and getattr(controller, "data_test_on", False))

        q1: asyncio.Queue = asyncio.Queue()
        q2: asyncio.Queue = asyncio.Queue()
        for p in proxies:
            q1.put_nowait(p)

        http_connector_limit = max_p1_workers
        http_session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(
                limit=http_connector_limit, force_close=True, enable_cleanup_closed=True),
            trust_env=False,
        )

        p1_workers: set = set()
        p2_workers: set = set()
        stopped_early = False
        skip_applied = False
        phase1_complete = False
        pause_handled = False

        async def teardown_run(timeout: float = 2.0) -> None:
            """Bounded teardown (spec #4): cancel workers, drain queues."""
            for t in list(p1_workers) + list(p2_workers):
                t.cancel()
            allw = list(p1_workers) + list(p2_workers)
            if allw:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*allw, return_exceptions=True), timeout=timeout)
                except Exception:
                    pass
            while not q1.empty():
                try:
                    q1.get_nowait(); q1.task_done()
                except Exception:
                    break
            while not q2.empty():
                try:
                    q2.get_nowait(); q2.task_done()
                except Exception:
                    break
            inflight["p1"] = 0
            inflight["p2"] = 0

        if controller is not None:
            controller.bind_runner_teardown(teardown_run)

        async def p1_worker() -> None:
            while True:
                proxy = None
                try:
                    proxy = await q1.get()
                except asyncio.CancelledError:
                    return                                  # cancelled while idle
                if proxy is None:
                    q1.task_done()
                    return                                  # retired via sentinel
                inflight["p1"] += 1
                accounted = False                           # True once task_done() ran
                try:
                    try:
                        deadline = time.monotonic() + phase1_wall
                        verdict = await asyncio.wait_for(
                            self.check(proxy, http_session, deadline=deadline),
                            timeout=phase1_wall)
                    except asyncio.TimeoutError:
                        verdict = Verdict(proxy=proxy, live=False, reason="phase1_wall_exceeded")
                    except Exception as e:
                        verdict = Verdict(proxy=proxy, live=False, reason=f"internal_{type(e).__name__}")
                        # NOTE: CancelledError is deliberately NOT caught here —
                        # it must funnel to the SINGLE outer handler below so
                        # inflight["p1"] is decremented exactly once. A nested
                        # handler here caused a double-decrement (counter went
                        # negative) and the supervisor then never saw the
                        # drained state -> infinite loop after skip/pause.
                    q1.task_done()
                    accounted = True
                    inflight["p1"] -= 1
                    acc["done"] += 1
                    if verdict.live:
                        acc["live"] += 1
                        # Phase-1 quality score (speed bits added in P2)
                        verdict.score = compute_score(verdict)
                        if data_on():
                            data_queued["n"] += 1
                            p2["total"] += 1
                            q2.put_nowait((proxy, verdict))
                            p2_trace(f"enqueued {proxy.url} (q2~{q2.qsize()}, "
                                     f"total={p2['total']})")
                            if phase1_complete:
                                await _maybe_await(on_p2, p2["done"], p2["total"])
                        await _maybe_await(on_live, verdict)
                    else:
                        reasons[verdict.reason or "unknown"] = reasons.get(verdict.reason or "unknown", 0) + 1
                        if on_dead is not None:
                            await _maybe_await(on_dead, verdict)
                    await _maybe_await(on_progress, acc["done"], acc["live"], total)
                except asyncio.CancelledError:
                    # SINGLE cancel funnel (pause / skip / stop / teardown):
                    # decrement inflight exactly once, account the queue slot,
                    # requeue only when the run will resume (not stop, not skip).
                    if not accounted:
                        inflight["p1"] -= 1
                        q1.task_done()                      # account the original get
                        if controller is None or not controller.stop_event.is_set():
                            if controller is None or not controller.skip_phase1_event.is_set():
                                q1.put_nowait(proxy)        # pause: requeue for resume
                    raise
                except Exception as e:                      # post-verdict callback failure
                    if not accounted:                       # guard: normal path already
                        inflight["p1"] -= 1                 # decremented before callbacks
                        q1.task_done()
                    acc["done"] += 1
                    reasons[f"cb_{type(e).__name__}"] = reasons.get(f"cb_{type(e).__name__}", 0) + 1

        async def p2_worker() -> None:
            while True:
                item = await q2.get()
                if item is None:
                    q2.task_done()
                    return                                  # retired via sentinel
                proxy, verdict = item
                inflight["p2"] += 1
                accounted = False
                counted = False                 # p2["done"] advanced exactly once
                owned = False
                attempt_t0 = time.monotonic()   # for the UI's per-attempt latency
                p2_trace(f"started {proxy.url}")
                await _maybe_await(on_p2_info, {        # UI: which proxy is being tested now
                    "event": "start", "ip": proxy.url,
                    "done": p2["done"], "total": p2["total"],
                    "passed": acc["strong"], "failed": p2_failed["n"],
                })

                async def count_attempt(reason: str) -> None:
                    # THE accounting invariant (root cause of the 2026-11-22
                    # "stuck at 1/8" stall): EVERY pulled q2 item advances
                    # p2["done"] exactly ONCE — pass, fail, or wall-kill — so
                    # the gold bar always sweeps 0% -> 100%. Every attempt also
                    # emits its UI row tier: STRONG (pass) or DATA_FAIL (fail).
                    nonlocal counted
                    if counted:
                        return
                    counted = True
                    ui_tier = "STRONG" if reason == "ok" else "DATA_FAIL"
                    if reason != "ok":
                        p2_failed["n"] += 1
                        verdict.reason = verdict.reason or reason
                    # final quality score: speed metrics from Phase 2 +
                    # Phase-1 rarity/anonymity/latency
                    verdict.score = compute_score(verdict)
                    p2["done"] = min(p2["total"], p2["done"] + 1)
                    p2_trace(f"finished {proxy.url} tier={ui_tier} "
                             f"reason={reason} ms={int((time.monotonic() - attempt_t0) * 1000)}")
                    await _maybe_await(on_p2, p2["done"], p2["total"])
                    await _maybe_await(on_p2_info, {    # UI telemetry + row event
                        "event": "done", "ip": proxy.url, "reason": reason,
                        "tier": ui_tier,
                        "latency_ms": verdict.latency_ms,
                        "p2_ms": int((time.monotonic() - attempt_t0) * 1000),
                        "score": verdict.score,
                        "dl_kbps": verdict.dl_kbps,
                        "ul_kbps": verdict.ul_kbps,
                        "dl_ms": verdict.dl_ms,
                        "ul_ms": verdict.ul_ms,
                        "country": verdict.country,
                        "anonymity": verdict.anonymity,
                        "sources_count": int(getattr(proxy, "sources_count", 1) or 1),
                        "done": p2["done"], "total": p2["total"],
                        "passed": acc["strong"], "failed": p2_failed["n"],
                    })

                try:
                    if proxy.proto == "http":
                        sess = http_session
                    else:
                        sess = aiohttp.ClientSession(
                            connector=ProxyConnector.from_url(
                                proxy.url, rdns=True,
                                force_close=True, enable_cleanup_closed=True),
                            trust_env=False)
                        owned = True
                    try:
                        async with data_sem:
                            ok, why, metrics = await asyncio.wait_for(
                                self.data_transfer_details(proxy, sess),
                                timeout=P2_WALL_S + 5.0)
                        q2.task_done()
                        accounted = True
                        inflight["p2"] -= 1
                        if ok:
                            verdict.tier = "STRONG"
                            verdict.dl_ms = int(metrics.get("dl_ms", 0))
                            verdict.ul_ms = int(metrics.get("ul_ms", 0))
                            verdict.dl_kbps = float(metrics.get("dl_kbps", 0.0))
                            verdict.ul_kbps = float(metrics.get("ul_kbps", 0.0))
                            acc["strong"] += 1
                            strong["n"] += 1
                            data_done["n"] += 1
                            await count_attempt("ok")
                            await _maybe_await(on_tier, verdict)
                        else:
                            # failed Phase-2 stays LIVE — but still counts toward
                            # the p2 progress bar (the attempt is what it tracks)
                            data_done["n"] += 1
                            await count_attempt(why or "unknown")
                    finally:
                        if owned:
                            try:
                                await sess.close()
                            except Exception:
                                pass
                except asyncio.CancelledError:
                    if not accounted:
                        inflight["p2"] -= 1
                        q2.task_done()                      # account the original get
                        if controller is None or not controller.stop_event.is_set():
                            q2.put_nowait(item)             # pause: requeue for resume
                    raise
                except Exception as e:                      # wall-kill / callback failure
                    if not accounted:                       # guard: transfer path already
                        inflight["p2"] -= 1                 # decremented before callbacks
                        q2.task_done()
                        accounted = True
                    why = ("p2_wall_exceeded" if isinstance(e, asyncio.TimeoutError)
                           else f"data_{type(e).__name__}")
                    await count_attempt(why)                # STILL advances the bar

        data_sem = asyncio.Semaphore(data_max)

        # spawn the FIXED Phase-1 worker pool (spec #3). Phase 2 is SEQUENTIAL
        # (UX requirement): the p2 pool is spawned by the supervisor top-up only
        # once phase1_complete, so the gold bar starts from 0% and fills
        # VISIBLY during the data-test phase instead of racing ahead of the
        # blue check-progress bar. LIVE finds queue into q2 meanwhile.
        for _ in range(max_p1_workers):
            t = asyncio.ensure_future(p1_worker())
            p1_workers.add(t)

        pause_f: Optional[asyncio.Future] = None
        try:
            while True:
                if controller is not None and controller.stop_event.is_set():
                    stopped_early = True
                    await teardown_run(2.0)                 # bounded teardown (spec #4)
                    break

                # ---- phase-1 completion marker (mathematical: every seeded
                #      proxy yields exactly one verdict -> done reaches total) ----
                if not phase1_complete and acc["done"] >= total:
                    phase1_complete = True
                    if data_on() and p2["total"] > 0:
                        await _maybe_await(on_p2, p2["done"], p2["total"])

                # ---- manual skip-to-phase2 transition (gold button) ----
                if (controller is not None and not skip_applied
                        and controller.skip_phase1_event.is_set() and not phase1_complete):
                    skip_applied = True
                    phase1_complete = True
                    while not q1.empty():                   # abort remaining Phase 1
                        try:
                            q1.get_nowait(); q1.task_done()
                        except Exception:
                            break
                    for t in list(p1_workers):
                        t.cancel()                          # in-flight dropped (spec)
                    if p1_workers:
                        try:
                            await asyncio.wait_for(
                                asyncio.gather(*p1_workers, return_exceptions=True),
                                timeout=2.0)
                        except Exception:
                            pass
                    p1_workers.clear()
                    inflight["p1"] = 0                      # invariant after gather (symmetric with pause)
                    # Phase 2 continues below on the LIVE already queued ✓
                    if not data_on():
                        await teardown_run(2.0)
                        break
                    if p2["total"] > 0:
                        await _maybe_await(on_p2, p2["done"], p2["total"])

                # ---- HARD pause: cancel pools instantly, requeue in-flight ----
                if controller is not None and controller.state == PAUSED and not pause_handled:
                    pause_handled = True
                    controller.pause_now.clear()            # consume the pause edge!
                    for t in list(p1_workers) + list(p2_workers):
                        t.cancel()
                    allw = list(p1_workers) + list(p2_workers)
                    if allw:
                        try:
                            await asyncio.wait_for(
                                asyncio.gather(*allw, return_exceptions=True), timeout=2.0)
                        except Exception:
                            pass
                    p1_workers.clear()
                    p2_workers.clear()
                    inflight["p1"] = 0
                    inflight["p2"] = 0
                    rw = asyncio.ensure_future(controller.resume_now.wait())
                    sw = asyncio.ensure_future(controller.stop_event.wait())
                    done2, _ = await asyncio.wait({rw, sw}, return_when=asyncio.FIRST_COMPLETED)
                    for t in (rw, sw):
                        t.cancel()
                    if controller.stop_event.is_set():
                        stopped_early = True
                        await teardown_run(2.0)
                        break
                    # Apply any worker-count changes made while paused (safe: zero workers live)
                    new_p1 = getattr(controller, "target_workers", None)
                    if new_p1 is not None:
                        new_p1 = max(1, min(int(new_p1), 1000))
                        if new_p1 != max_p1_workers:
                            if new_p1 > http_connector_limit:
                                try:
                                    await http_session.close()
                                except Exception:
                                    pass
                                http_connector_limit = new_p1
                                http_session = aiohttp.ClientSession(
                                    connector=aiohttp.TCPConnector(
                                        limit=http_connector_limit,
                                        force_close=True,
                                        enable_cleanup_closed=True),
                                    trust_env=False,
                                )
                            max_p1_workers = new_p1
                    new_p2 = getattr(controller, "target_data_workers", None)
                    if new_p2 is not None:
                        new_p2 = max(1, min(int(new_p2), 20))
                        if new_p2 != data_max:
                            data_max = new_p2
                            data_sem = asyncio.Semaphore(data_max)
                    controller.resume_now.clear()
                    controller.pause_now.clear()            # guarantee no busy-spin on resume
                    pause_handled = False
                    continue

                # ---- top up worker pools ----
                if not phase1_complete and len(p1_workers) < max_p1_workers:
                    while len(p1_workers) < max_p1_workers:
                        t = asyncio.ensure_future(p1_worker())
                        p1_workers.add(t)
                if phase1_complete and data_on() and len(p2_workers) < data_max:
                    while len(p2_workers) < data_max:
                        t = asyncio.ensure_future(p2_worker())
                        p2_workers.add(t)

                # ---- completion ----
                p1_drained = phase1_complete and q1.empty() and inflight["p1"] == 0
                p2_drained = (not data_on()) or (q2.empty() and inflight["p2"] == 0)
                if p1_drained and p2_drained:
                    for t in list(p1_workers) + list(p2_workers):
                        t.cancel()                          # retire workers
                    allw = list(p1_workers) + list(p2_workers)
                    if allw:
                        try:
                            await asyncio.wait_for(
                                asyncio.gather(*allw, return_exceptions=True), timeout=2.0)
                        except Exception:
                            pass
                    p1_workers.clear()
                    p2_workers.clear()
                    break

                # ---- wait for worker exit / pause wake ----
                waiters = set(p1_workers) | set(p2_workers)
                if controller is not None:
                    if pause_f is not None and not pause_f.done():
                        pause_f.cancel()                    # drop the stale waiter (no leak)
                    pause_f = asyncio.ensure_future(controller.pause_now.wait())
                    target = waiters | {pause_f}
                else:
                    target = waiters
                if not target:
                    await asyncio.sleep(0.05)
                    continue
                done, _ = await asyncio.wait(
                    target, timeout=0.3, return_when=asyncio.FIRST_COMPLETED
                )
                if pause_f is not None and pause_f in done:
                    pause_f.cancel()
                for t in done:
                    p1_workers.discard(t)
                    p2_workers.discard(t)
        finally:
            if pause_f is not None and not pause_f.done():
                pause_f.cancel()
            for t in list(p1_workers) + list(p2_workers):
                t.cancel()
            allw = list(p1_workers) + list(p2_workers)
            if pause_f is not None:
                allw.append(pause_f)
            if allw:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*allw, return_exceptions=True), timeout=2.0)
                except Exception:
                    pass
            await http_session.close()

        self.last_reasons = reasons
        return {
            "total": total,
            "checked": acc["done"],
            "live": acc["live"],
            "dead": acc["done"] - acc["live"],
            "strong": strong["n"],
            "stopped_early": stopped_early,
        }

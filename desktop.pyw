# -*- coding: utf-8 -*-
"""NEXUS GUI bridge: pywebview window (main thread) + asyncio engine (daemon thread).

    desktop.pyw               normal run — double-click or `pyw desktop.pyw`
                              (.pyw => pythonw => NO black console window)
    NEXUS_SMOKE=1             self-test: verify JS<->Python bridge + DOM, exit
    python.exe desktop.pyw    debug run WITH console output

Threading model (the critical part):
    * pywebview owns the OS window + its GUI event loop on the MAIN thread.
    * The whole proxhunter engine (grabber/checker/writer) runs on a dedicated
      daemon thread with its own asyncio loop — heavy network I/O never blocks
      the UI.
    * JS -> Python: pywebview routes api.* calls to worker threads; every
      method here marshals into the engine loop via run_coroutine_threadsafe /
      call_soon_threadsafe.
    * Python -> JS: the UiBridge batches events and calls window.evaluate_js
      at ~8 Hz, updating only text nodes / appending lines (no DOM reload).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Dict, List, Optional

if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR))
else:
    BASE_DIR = Path(__file__).resolve().parent
    RESOURCE_DIR = BASE_DIR
    sys.path.insert(0, str(BASE_DIR / "src"))

import webview  # pywebview  # noqa: E402

from proxhunter import __version__                       # noqa: E402
from proxhunter.checker import Checker, detect_real_ip, p2_trace   # noqa: E402
from proxhunter.config import Settings, normalize_target_url   # noqa: E402
from proxhunter.controller import Controller             # noqa: E402
from proxhunter.grabber import Grabber, parse_line       # noqa: E402
from proxhunter.writer import LiveWriter                 # noqa: E402

HTML_PATH = Path(os.environ.get(
    "NEXUS_HTML",
    str(RESOURCE_DIR / "gui" / "index.html"),
))
ICON_PATH = RESOURCE_DIR / "gui" / "icon.ico"
OUTPUT_DIR = BASE_DIR / "output"
SETTINGS_PATH = BASE_DIR / "settings.json"
EXPORT_ERROR_LOG = BASE_DIR / "export_error.log"
SMOKE = os.environ.get("NEXUS_SMOKE", "").strip().lower() in ("1", "true", "yes")

# Explicit push_event kind -> JS handler suffix map. NEVER guess with
# .capitalize(): "tier".capitalize() == "Tier" but the JS handler is
# __nexusTierUpdate — the old guessing generated window.__nexusTier(...)
# (undefined function), evaluate_js raised TypeError INSIDE the flusher's
# try/except and EVERY Phase-2 row event was silently dropped — the real-run
# "right pane stays completely empty" bug (proved via p2_trace.log 2026-11-22).
EVENT_JS_NAME = {
    "tier": "TierUpdate",
    "status": "Status",
    "toast": "Toast",
    "finish": "Finish",
}


# ======================================================================
# dialog helpers (spec: sanitize dir, version-compat constants, fallbacks)
# ======================================================================
def _safe_dialog_dir(raw: Optional[str]) -> str:
    """Strictly validate the persisted folder; never hand create_file_dialog
    a missing/non-existent path. Fallback: Desktop, then cwd."""
    if raw and os.path.isdir(raw):
        return raw
    desktop = os.path.join(os.path.expanduser("~"), "Desktop")
    if os.path.isdir(desktop):
        return desktop
    return os.getcwd()


def _save_dialog_const():
    """pywebview version compat: FileDialog.SAVE (>=5) or SAVE_DIALOG (legacy)."""
    fd = getattr(webview, "FileDialog", None)
    if fd is not None and hasattr(fd, "SAVE"):
        return fd.SAVE
    return getattr(webview, "SAVE_DIALOG", "save")


def _open_dialog_const():
    """pywebview version compat: FileDialog.OPEN (>=5) or OPEN_DIALOG (legacy)."""
    fd = getattr(webview, "FileDialog", None)
    if fd is not None and hasattr(fd, "OPEN"):
        return fd.OPEN
    return getattr(webview, "OPEN_DIALOG", "open")


def _normalize_dialog_result(files) -> Optional[str]:
    """create_file_dialog may return a str (SAVE_DIALOG) or a list/tuple."""
    if files is None:
        return None
    if isinstance(files, (list, tuple)):
        return str(files[0]) if files else None
    return str(files)


def _tkinter_save_dialog(start_dir: str, save_filename: str) -> Optional[str]:
    """Native Windows Save-As fallback for when the pywebview dialog fails
    (runs on a js_api worker thread; the Tk root is short-lived + topmost)."""
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        try:
            path = filedialog.asksaveasfilename(
                parent=root, title="Export proxies",
                defaultextension=".txt",
                initialdir=start_dir if os.path.isdir(start_dir) else None,
                initialfile=save_filename,
                filetypes=[("Text Files", "*.txt"), ("All files", "*.*")])
        finally:
            try:
                root.destroy()
            except Exception:
                pass
        return path or None
    except Exception as e:
        _log_export_error(e)
        return None


def _log_export_error(e: Exception) -> None:
    """pythonw has no console — persist dialog failures to export_error.log."""
    try:
        log = BASE_DIR / "export_error.log"
        with open(log, "a", encoding="utf-8") as f:
            f.write(f"\n[{time.strftime('%Y-%m-%dT%H:%M:%S')}] export dialog failure\n")
            f.write("".join(traceback.format_exception(type(e), e, e.__traceback__)))
            f.write("\n")
    except Exception:
        pass


# ======================================================================
# Python -> JS bridge (batched, ~8 Hz, text-node updates only)
# ======================================================================
class UiBridge:
    def __init__(self):
        self._lines: List[List] = []            # [[url, latency_ms], ...]
        self._stats: Dict = {}
        self._events: List[Dict] = []           # {"kind": toast|status|finish, "payload": ...}
        self._dirty = False

    def reset_for_run(self, run_id: int) -> None:
        """Drop any stale queued events/lines/stats from an earlier run."""
        self._lines = []
        self._events = []
        self._stats = {"run_id": int(run_id)}
        self._dirty = True

    # called from engine-loop coroutines --------------------------------
    def push_line(self, url: str, latency_ms: int, tier: str = "LIVE",
                  details: Optional[Dict] = None) -> None:
        # [url, latency_ms, tier, details] — details carries score/country/
        # anonymity/sources_count so the row can show quality badges.
        self._lines.append([url, latency_ms, tier, details or {}])

    def push_stats(self, **kw) -> None:
        self._stats.update(kw)
        self._dirty = True

    def push_event(self, kind: str, payload=None) -> None:
        self._events.append({"kind": kind, "payload": payload})

    # the flusher task ---------------------------------------------------
    async def flusher(self, window) -> None:
        while True:
            await asyncio.sleep(0.15)
            payload: Dict = {}
            if self._dirty and self._stats:
                payload.update(self._stats)
                self._dirty = False
            if self._lines:
                payload["lines"] = self._lines[:200]
                self._lines = self._lines[200:]
            events, self._events = self._events, []
            if not payload and not events:
                continue
            if payload:
                try:
                    window.evaluate_js(f"window.__nexusPush({json.dumps(payload)})")
                except Exception as e:
                    p2_trace(f"js_error kind=push err={type(e).__name__}:{str(e)[:120]}")
            for ev in events:
                kind = str(ev.get("kind") or "-")
                try:
                    js_payload = json.dumps(ev["payload"])
                    fn = EVENT_JS_NAME.get(kind, kind.capitalize())
                    js = f"window.__nexus{fn}({js_payload})"
                    window.evaluate_js(js)
                    if kind == "tier":
                        p2_trace(f"js_dispatched {js[:160]}")
                except Exception as e:
                    # never retry-swallow silently under pythonw: log and move on
                    p2_trace(f"js_error kind={kind} "
                             f"err={type(e).__name__}:{str(e)[:120]}")


# ======================================================================
# engine: asyncio loop on a daemon thread
# ======================================================================
class Engine:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self._window = None
        self.controller: Optional[Controller] = None
        self.task: Optional[object] = None
        self.state = "idle"          # idle | grabbing | running | done
        self.verdicts: List[object] = []   # LIVE/STRONG verdicts of the last run
        self._run_seq = 0
        self._active_run_id = 0
        self._thread = threading.Thread(target=self._run, daemon=True, name="nexus-engine")
        self._thread.start()

    def set_window(self, win):
        self._window = win

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def call_soon(self, fn, *args) -> None:
        self.loop.call_soon_threadsafe(fn, *args)

    async def _await_or_stop(self, coro, controller: Controller):
        """Run a pre-check coroutine (detect_real_ip / grabber) and cancel it
        immediately if the user hits STOP while grabbing."""
        work = asyncio.ensure_future(coro)
        stop_w = asyncio.ensure_future(controller.stop_event.wait())
        try:
            done, _ = await asyncio.wait(
                {work, stop_w}, return_when=asyncio.FIRST_COMPLETED
            )
            if stop_w in done and not work.done():
                work.cancel()
                try:
                    await work
                except (asyncio.CancelledError, Exception):
                    pass
                return None, True
            return work.result(), False
        finally:
            if not stop_w.done():
                stop_w.cancel()

    # ------------------------------------------------------------------
    async def run_config(self, cfg: Dict, bridge: UiBridge,
                         run_id: Optional[int] = None) -> dict:
        if run_id is None:
            self._run_seq += 1
            run_id = self._run_seq
            self._active_run_id = run_id

        controller = Controller()
        self.controller = controller
        bridge.reset_for_run(run_id)

        def is_current() -> bool:
            return self._active_run_id == run_id

        protocols = [p for p in (cfg.get("protocols") or []) if p]
        allowed = {"http" if p in ("http", "https") else p for p in protocols}
        # provider allow-list (None = all) + scrape limit (None = unlimited)
        selected_providers = cfg.get("selected_providers") or None
        if selected_providers:
            selected_providers = [str(p) for p in selected_providers]
        scrape_limit = cfg.get("scrape_limit")
        scrape_limit = max(1, int(scrape_limit)) if scrape_limit else None
        target_url = normalize_target_url(cfg.get("target_url"))
        settings = Settings(
            proto="all",
            workers=max(1, min(int(cfg.get("threads") or 100), 1000)),
            timeout=max(2.0, min(float(cfg.get("timeout") or 5), 15.0)),
            target=target_url,
            output_dir=OUTPUT_DIR,
            providers=selected_providers,
            scrape_limit=scrape_limit,
            data_test_enabled=bool(cfg.get("data_test_enabled")),
            data_workers=max(1, min(int(cfg.get("data_workers") or 2), 20)),
        )
        # fast path: single protocol -> grab only matching feeds
        if len(allowed) == 1:
            settings.proto = next(iter(allowed))
        controller.data_test_on = settings.data_test_enabled
        self.data_test_on = settings.data_test_enabled
        self.state = "grabbing"
        bridge.push_event("status", ["grabbing", None])
        # clear STALE per-run stats — UiBridge._stats merges keys forever, so
        # without this reset the new run would re-send the PREVIOUS run's
        # p2_done/p2_total/p2_failed (gold bar + STRONG CHECKING card lie
        # between runs; proved by the real-run pipeline test 2026-11-22).
        bridge.push_stats(run_id=run_id, is_running=True,
                          total=0, checked=0, live=0, dead=0, strong=0,
                          p2_done=0, p2_total=0, p2_failed=0,
                          p2_current="", p2_last="")

        try:
            real_ip, stopped = await self._await_or_stop(detect_real_ip(), controller)
            if stopped:
                msg = "Stopped during startup"
                if is_current():
                    self.state = "done"
                    bridge.push_stats(run_id=run_id, is_running=False)
                    bridge.push_event("finish", {"message": msg, "files": str(settings.output_dir), "run_id": run_id})
                return {"total": 0, "checked": 0, "live": 0, "dead": 0, "strong": 0, "stopped_early": True}
            real_ip = real_ip or ""

            # ---- grab (online feeds, optionally replaced by local list) ----
            if cfg.get("source") == "local":
                local: List = []
                file_path = cfg.get("local_file_path")
                if file_path:
                    p = Path(str(file_path))
                    if p.is_file():
                        default = "http" if settings.proto == "all" else settings.proto
                        for ln in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                            parsed = parse_line(ln, default_proto=default, source=f"local:{p.name}")
                            if parsed and parsed.proto in allowed:
                                local.append(parsed)
                    else:
                        bridge.push_event("toast", f"Local file not found: {file_path} — using online feeds")
                raw = cfg.get("local_proxies") or []
                for ln in raw:
                    parsed = parse_line(str(ln), default_proto="http", source="local")
                    if parsed and parsed.proto in allowed:
                        local.append(parsed)
                if local:
                    proxies = local
                    bridge.push_event("toast", f"Local mode: {len(local)} proxies parsed from file")
                else:
                    bridge.push_event("toast", "Local list empty/invalid — using online feeds")
                    proxies, stopped = await self._await_or_stop(
                        Grabber(settings).gather(log=lambda m: None), controller
                    )
                    if stopped:
                        msg = "Stopped while fetching sources"
                        if is_current():
                            self.state = "done"
                            bridge.push_stats(run_id=run_id, is_running=False)
                            bridge.push_event("finish", {"message": msg, "files": str(settings.output_dir), "run_id": run_id})
                        return {"total": 0, "checked": 0, "live": 0, "dead": 0, "strong": 0, "stopped_early": True}
            else:
                proxies, stopped = await self._await_or_stop(
                    Grabber(settings).gather(log=lambda m: None), controller
                )
                if stopped:
                    msg = "Stopped while fetching sources"
                    if is_current():
                        self.state = "done"
                        bridge.push_stats(run_id=run_id, is_running=False)
                        bridge.push_event("finish", {"message": msg, "files": str(settings.output_dir), "run_id": run_id})
                    return {"total": 0, "checked": 0, "live": 0, "dead": 0, "strong": 0, "stopped_early": True}

            proxies = proxies or []
            if settings.proto == "all":
                proxies = [p for p in proxies if p.proto in allowed]

            # final dedupe (host, port, proto)
            seen = set()
            uniq = []
            for p in proxies:
                key = (p.host, p.port, p.proto)
                if key not in seen:
                    seen.add(key)
                    uniq.append(p)
            proxies = uniq

            if controller.stop_event.is_set():
                msg = "Stopped before checking started"
                if is_current():
                    self.state = "done"
                    bridge.push_stats(run_id=run_id, is_running=False)
                    bridge.push_event("finish", {"message": msg, "files": str(settings.output_dir), "run_id": run_id})
                return {"total": len(proxies), "checked": 0, "live": 0, "dead": 0, "strong": 0, "stopped_early": True}

            bridge.push_stats(run_id=run_id, is_running=True, total=len(proxies))
            self.state = "running"
            bridge.push_event("status", ["running", None])

            # ---- check + real-time disk output -----------------------------
            writer = LiveWriter(settings.output_dir, sorted(allowed))
            await writer.open()
            checker = Checker(settings, real_ip=real_ip)
            self.verdicts = []
            strong = {"n": 0}

            async def on_live(v):
                if not is_current():
                    return
                self.verdicts.append(v)
                bridge.push_line(v.url, v.latency_ms, v.tier, {
                    "score": v.score,
                    "country": v.country,
                    "anonymity": v.anonymity,
                    "sources_count": int(getattr(v.proxy, "sources_count", 1) or 1),
                })
                await writer.write_live(v)

            async def on_tier(v):
                if not is_current():
                    return
                # strong counting only — the JS ROW event now comes exclusively
                # from on_p2_info (one row per attempt: STRONG or DATA_FAIL), so
                # passes are never double-rendered.
                strong["n"] += 1
                bridge.push_stats(run_id=run_id, is_running=True, strong=strong["n"])

            async def on_p2(done, total):
                if not is_current():
                    return
                bridge.push_stats(run_id=run_id, is_running=True, p2_done=done, p2_total=total)

            async def on_p2_info(info):
                if not is_current():
                    return
                bridge.push_stats(run_id=run_id, is_running=True,
                                  p2_failed=int(info.get("failed", 0)),
                                  p2_current=str(info.get("ip", "")),
                                  p2_last=str(info.get("reason", "")))
                if info.get("event") == "done":
                    # ONE row event per completed Phase-2 attempt: tier STRONG or
                    # DATA_FAIL (+ short reason + quality metrics). Failed proxies
                    # are NOT added to any strong export collection — their
                    # Verdict.tier stays "LIVE", so backend export filters
                    # (tier == "STRONG") are structurally safe.
                    bridge.push_event("tier", [str(info.get("ip", "")),
                                               int(info.get("latency_ms", 0)),
                                               str(info.get("tier", "DATA_FAIL")),
                                               str(info.get("reason", "")),
                                               {
                                                   "score": float(info.get("score") or 0.0),
                                                   "dl_kbps": float(info.get("dl_kbps") or 0.0),
                                                   "ul_kbps": float(info.get("ul_kbps") or 0.0),
                                                   "dl_ms": int(info.get("dl_ms") or 0),
                                                   "ul_ms": int(info.get("ul_ms") or 0),
                                                   "p2_ms": int(info.get("p2_ms") or 0),
                                                   "country": str(info.get("country") or ""),
                                                   "anonymity": str(info.get("anonymity") or ""),
                                                   "sources_count": int(info.get("sources_count") or 1),
                                               }])
                    p2_trace(f"js_enqueued tier event "
                             f"{info.get('tier')}/{info.get('reason')} for {info.get('ip')}")

            async def on_progress(done, live, total):
                if not is_current():
                    return
                bridge.push_stats(run_id=run_id, is_running=True,
                                  checked=done, live=live, dead=done - live, total=total)

            try:
                result = await checker.run(
                    proxies, on_live=on_live, on_progress=on_progress, on_tier=on_tier,
                    on_p2=on_p2, on_p2_info=on_p2_info, controller=controller
                )
            finally:
                await writer.close()

            if is_current():
                self.state = "done"
                bridge.push_stats(run_id=run_id, is_running=False,
                                  checked=result["checked"], live=result["live"],
                                  dead=result["dead"], total=result["total"])
                if result.get("stopped_early"):
                    msg = f"Stopped early — {result['live']} live saved to {settings.output_dir}"
                else:
                    msg = f"Validation complete — {result['live']} live saved to {settings.output_dir}"
                bridge.push_event("finish", {
                    "message": msg, "files": str(settings.output_dir), "run_id": run_id
                })
            return result
        finally:
            if self.controller is controller:
                self.controller = None
            if is_current() and self.state in ("grabbing", "running"):
                self.state = "done"


# ======================================================================
# JS -> Python API (exposed via js_api)
# Note: pywebview reflects all public attributes. Prefix private helper
# objects with '_' so pywebview won't inspect COM/native objects recursively!
# ======================================================================
class BackendApi:
    def __init__(self, engine: Engine, bridge: UiBridge):
        self._engine = engine
        self._bridge = bridge
        self.last_ping: Optional[str] = None

    def start_process(self, config: dict) -> dict:
        if self._engine.task is not None and not self._engine.task.done():
            return {
                "ok": False,
                "busy": True,
                "state": self._engine.state,
                "run_id": self._engine._active_run_id,
                "error": "Engine is still running/stopping — wait a moment",
            }
        self._engine._run_seq += 1
        run_id = self._engine._run_seq
        self._engine._active_run_id = run_id
        self._engine.state = "grabbing"
        self._engine.task = self._engine.submit(
            self._engine.run_config(dict(config), self._bridge, run_id=run_id)
        )
        return {"ok": True, "run_id": run_id}

    def toggle_pause(self, threads=None, data_workers=None) -> dict:
        controller = self._engine.controller
        if controller is None:
            return {"ok": False, "error": "not running"}
        def _do():
            if controller.state == "PAUSED" and (threads is not None or data_workers is not None):
                controller.set_workers(threads, data_workers)
            controller.toggle()
            self._bridge.push_stats(paused=(controller.state == "PAUSED"))
        self._engine.call_soon(_do)
        return {"ok": True, "state": controller.state}

    def set_workers(self, threads=None, data_workers=None) -> dict:
        """Update target Phase-1 / Phase-2 worker counts (applied on resume)."""
        controller = self._engine.controller
        if controller is None:
            return {"ok": False, "error": "not running"}
        self._engine.call_soon(controller.set_workers, threads, data_workers)
        return {"ok": True}

    def stop_process(self) -> dict:
        controller = self._engine.controller
        if controller is None:
            return {"ok": False, "error": "not running"}
        self._engine.call_soon(controller.stop)
        self._engine.call_soon(
            lambda: self._bridge.push_stats(paused=False)
        )
        self._engine.call_soon(
            lambda: self._bridge.push_event("toast", "Stopping — cancelling in-flight checks…")
        )
        return {"ok": True}

    def ping(self, msg: str = None) -> dict:
        """Lets the frontend verify the bridge; also used by the smoke test."""
        self.last_ping = msg or "ping"
        return {"ok": True, "backend": "proxhunter", "version": __version__}

    def copy_to_clipboard(self, text: str) -> dict:
        """Last-resort clipboard write for the click-to-copy fallback chain
        (navigator.clipboard -> execCommand -> this). Uses clip.exe on stdin."""
        try:
            import subprocess
            subprocess.run("clip", input=str(text).encode("utf-8", "replace"),
                           check=False, timeout=3)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ------------------------------------------------------------------
    # settings persistence + native file picker (v5)
    # ------------------------------------------------------------------
    def save_settings(self, settings: dict) -> dict:
        """Persist the UI configuration to settings.json (atomic replace)."""
        try:
            data = dict(settings or {})
            data["saved_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            tmp = SETTINGS_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(str(tmp), str(SETTINGS_PATH))
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def load_settings(self) -> dict:
        try:
            if SETTINGS_PATH.is_file():
                return json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
        return {}

    def select_local_file(self) -> dict:
        """Native OS file picker; returns the chosen path + raw line count."""
        win = self._engine._window
        if win is None:
            return {"ok": False, "error": "window not ready"}
        try:
            files = win.create_file_dialog(
                _open_dialog_const(), allow_multiple=False,
                file_types=("Text Files (*.txt)", "All files (*.*)"),
            )
        except Exception as e:
            return {"ok": False, "error": str(e)}
        if not files:
            return {"ok": False, "canceled": True}
        path = files[0]
        count = 0
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                count = sum(1 for ln in f if ln.strip())
        except OSError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "path": path, "lines": count}

    def export_proxies(self, kind: str = "all", dialog_fn=None) -> dict:
        """Unified single-file export: 'all' = LIVE+STRONG, 'strong' = STRONG only.

        Opens a SAVE_DIALOG starting in the sanitized last_export_dir (spec:
        os.path.isdir validation, never a missing path) and writes
        protocol://IP:PORT lines (one per proxy). If the pywebview dialog
        raises, falls back to a native tkinter Save-As automatically. Always
        returns a structured {ok, path, count, error} response.

        ``dialog_fn`` overrides the dialog for headless tests."""
        try:
            return self._export_proxies_impl(kind, dialog_fn)
        except Exception as e:
            _log_export_error(e)
            return {"ok": False, "path": "", "count": 0, "error": f"{type(e).__name__}: {e}"}

    def _export_proxies_impl(self, kind: str, dialog_fn) -> dict:
        verdicts = list(self._engine.verdicts or [])
        if kind == "strong":
            rows = [v for v in verdicts if v.tier == "STRONG" and v.live]
        else:
            rows = [v for v in verdicts if v.live]
        if not rows:
            return {"ok": False, "path": "", "count": 0,
                    "error": "Nothing to export yet — run a check first"}

        # sanitize the persisted folder (spec #2): isdir or clean fallback
        try:
            raw_dir = self.load_settings().get("last_export_dir", "") or ""
        except Exception:
            raw_dir = ""
        start_dir = _safe_dialog_dir(raw_dir)

        path = None
        canceled = False
        if dialog_fn is not None:
            path = _normalize_dialog_result(dialog_fn(start_dir))  # headless test/override hook
        else:
            win = self._engine._window
            try:
                if win is None:
                    raise RuntimeError("pywebview window not ready")
                files = win.create_file_dialog(
                    _save_dialog_const(), directory=start_dir,
                    save_filename="export.txt",
                    file_types=("Text Files (*.txt)", "All files (*.*)"),
                )
                path = _normalize_dialog_result(files)
            except Exception as e:
                _log_export_error(e)                    # pythonw would swallow this
                path = _tkinter_save_dialog(start_dir, "export.txt")   # native fallback

        if not path:
            canceled = True
        if canceled:
            return {"ok": False, "path": "", "count": 0, "error": "Export canceled"}

        path = str(path)
        if not path.lower().endswith(".txt"):
            path += ".txt"

        content = "\n".join(v.url for v in rows) + "\n"
        try:
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)   # never fail on a missing folder
            target.write_text(content, encoding="utf-8")
        except OSError as e:
            _log_export_error(e)
            return {"ok": False, "path": "", "count": 0, "error": f"write failed: {e}"}

        try:
            st = self.load_settings()
            st["last_export_dir"] = str(Path(path).parent)   # folder only, not filename
            self.save_settings(st)
        except Exception:
            pass
        return {"ok": True, "path": path, "count": len(rows), "error": ""}

    def skip_to_phase2(self) -> dict:
        """Gold button: abort remaining Phase-1 checks and run Phase 2 (1MB
        DL/UL) immediately on the LIVE proxies found so far."""
        engine = self._engine
        controller = engine.controller
        if controller is None or engine.state != "running":
            return {"ok": False, "error": "not running"}
        if controller.state == "PAUSED":
            return {"ok": False, "error": "Resume first before starting Data Test"}
        if not getattr(engine, "data_test_on", False):
            return {"ok": False, "error": "Data Test is not enabled"}
        engine.call_soon(controller.skip_to_phase2)
        return {"ok": True}

    def get_status(self) -> dict:
        controller = self._engine.controller
        return {
            "state": self._engine.state,
            "paused": bool(controller and controller.state == "PAUSED"),
            "output_dir": str(OUTPUT_DIR),
        }


# ======================================================================
# window bootstrap
# ======================================================================
def main() -> int:
    engine = Engine()
    bridge = UiBridge()
    api = BackendApi(engine, bridge)

    try:
        webview.settings["ALLOW_DOWNLOADS"] = True   # for the Export .TXT button
    except Exception:
        pass

    # cache-bust: unique query per html edit so WebView2 never serves a stale copy
    html_load = str(HTML_PATH)
    try:
        html_load = f"{html_load}?v={int(HTML_PATH.stat().st_mtime)}"
    except OSError:
        pass

    window = webview.create_window(
        "ProxHunter",
        html_load,
        js_api=api,
        width=1280, height=1020,
        resizable=False,            # fixed layout — cannot be stretched or shrunk
        background_color="#060911",
    )
    engine.set_window(window)

    async def bootstrap():
        engine.loop.create_task(bridge.flusher(window))
        try:
            window.evaluate_js("window.__nexusPing && window.__nexusPing()")
        except Exception:
            pass

    def on_loaded(*args, **kwargs):
        if getattr(window, "_bootstrapped", False):
            return                      # reload (hydration test) — bootstrap once
        window._bootstrapped = True
        engine.submit(bootstrap())
        if SMOKE:
            def verify():
                orig_settings_bytes = SETTINGS_PATH.read_bytes() if SETTINGS_PATH.is_file() else None
                time.sleep(2.0)                     # let page scripts finish binding
                js = (
                    "JSON.stringify({"
                    "p0: (function(){ if (window.pywebview && window.pywebview.api) {"
                    "  window.pywebview.api.select_local_file = async function(){ return {ok:true, path:'C:/stub/stub.txt', lines:1}; };"
                    " } return true; })(),"
                    "fns: (typeof getSelectedProviders === 'function') && "
                    "     (typeof getScrapeLimit === 'function') && "
                    "     (typeof setSystemStatus === 'function'),"
                    "pills: document.querySelectorAll('.provider-checkbox').length,"
                    "b1: (function(){"
                    "  const boxes = [...document.querySelectorAll('.provider-checkbox')];"
                    "  boxes[0].checked = false; boxes[1].checked = false; boxes[2].checked = false;"
                    "  document.getElementById('providerAll').click();"   # any unchecked -> ALL
                    "  const rechecked = boxes.every(b => b.checked);"
                    "  document.getElementById('providerAll').click();"  # 100% -> all unchecked
                    "  const uncheckedAll = boxes.every(b => !b.checked);"
                    "  boxes.forEach(b => { b.checked = true; });"
                    "  if (typeof updateProviderUI === 'function') updateProviderUI();"
                    "  return rechecked && uncheckedAll;"
                    "})(),"
                    "b2: (function(){"
                    "  const t = document.getElementById('providerToggle');"
                    "  const wrap = document.getElementById('providerGridWrap');"
                    "  const openBefore = wrap.classList.contains('expanded');"
                    "  t.click();"
                    "  const opened = wrap.classList.contains('expanded');"
                    "  const counter = t.textContent;"
                    "  t.click();"
                    "  const closed = !wrap.classList.contains('expanded');"
                    "  return (!openBefore) && opened && closed && counter.includes('Selected');"
                    "})(),"
                    "b3: (function(){"
                    "  state.localFilePath = 'C:/test/proxies.txt';"   # prevent auto-picker in headless smoke
                    "  document.getElementById('btnSourceLocal').click();"
                    "  const panel = document.getElementById('localSourcePanel');"
                    "  const browseEl = document.getElementById('btnBrowseFile');"
                    "  const r = {"
                    "    onlineHidden: document.getElementById('onlineSourcePanel').classList.contains('hidden'),"
                    "    localShown: !panel.classList.contains('hidden'),"
                    "    exists: !!browseEl,"
                    "    opNull: browseEl ? browseEl.offsetParent === null : null,"
                    "    h: browseEl ? browseEl.getBoundingClientRect().height : null,"
                    "    disp: browseEl ? getComputedStyle(browseEl).display : null,"
                    "    disabled: browseEl ? browseEl.disabled : null,"
                    "    panelDisp: getComputedStyle(panel).display,"
                    "    onlineBack: false,"
                    "    ancestors: (function(){"
                    "      const out = [];"
                    "      let e = browseEl ? browseEl.parentElement : null;"
                    "      while (e && e !== document.body) {"
                    "        const d = getComputedStyle(e).display;"
                    "        out.push(e.tagName + '[' + String(e.id || e.className).slice(0, 40) + ']=' + d);"
                    "        if (d === 'none') break;"
                    "        e = e.parentElement;"
                    "      }"
                    "      return out.join(' | ');"
                    "    })()"
                    "  };"
                    "  r.noAutoPick = state.localFilePath === 'C:/test/proxies.txt';"
                    "  document.getElementById('btnSourceOnline').click();"
                    "  r.onlineBack = !document.getElementById('onlineSourcePanel').classList.contains('hidden');"
                    "  document.getElementById('btnSourceLocal').click();\n"
                    "  return JSON.stringify(r);"
                    "})(),"
                    "t1: (typeof getTargetUrl === 'function') && getTargetUrl() === 'https://www.google.com/generate_204',"
                    "t1raw: (typeof getTargetUrl === 'function') ? String(getTargetUrl()) : ('nf:' + typeof getTargetUrl),"
                    "t2raw: document.getElementById('targetBtnLabel').textContent,"
                    "l1: window.pywebview.api && typeof window.pywebview.api.select_local_file === 'function',"
                    "g1: typeof updateGoldStartButton === 'function' && typeof resetStartButton === 'function'"
                    "     && document.getElementById('btnStartLabel') !== null,"
                    "g2: window.pywebview.api && typeof window.pywebview.api.skip_to_phase2 === 'function',"
                    "b5: (function(){"
                    "  if (typeof appendProxyToConsole !== 'function') return false;"
                    "  appendProxyToConsole('http://1.2.3.4:80', 100, 'LIVE');"
                    "  appendProxyToConsole('http://5.6.7.8:8080', 150, 'LIVE');"
                    "  appendProxyToConsole('socks5://9.9.9.9:1080', 200, 'STRONG');"
                    "  const lp = document.getElementById('livePane');"
                    "  const sp = document.getElementById('strongPane');"
                    "  const okL = lp.querySelectorAll('[data-proxy]').length === 2;"
                    "  const okS = sp.querySelectorAll('[data-proxy]').length === 1;"
                    "  const noLeftDup = ![...lp.querySelectorAll('[data-proxy]')]"
                    "    .some(r => r.dataset.proxy === 'socks5://9.9.9.9:1080');"
                    "  const strongBadge = sp.lastElementChild.textContent.indexOf('[STRONG]') >= 0;"
                    "  const clickable = sp.lastElementChild.classList.contains('proxy-row')"
                    "    && getComputedStyle(sp.lastElementChild).cursor === 'pointer';"
                    "  const scrollable = getComputedStyle(lp).overflowY === 'auto' && getComputedStyle(sp).overflowY === 'auto';"
                    "  return okL && okS && noLeftDup && scrollable && strongBadge && clickable;"
                    "})(),"
                    "push: (function(){"
                    "  try {"
                    "    state.capturedProxies = []; els.livePane.innerHTML = ''; els.strongPane.innerHTML = '';"
                    "    els.strongPane.appendChild(els.strongPlaceholder); els.strongPlaceholder.classList.remove('hidden');"
                    "    window.__nexusPush({total: 5, checked: 2, live: 1, dead: 1, strong: 1,"
                    "      lines: [['http://7.7.7.7:80', 120, 'LIVE', {score: 77, country: 'DE', anonymity: 'elite'}], ['socks5://8.8.8.8:1080', 300, 'STRONG']]});"
                    "    const liveRow = proxyRowOf(els.livePane, 'http://7.7.7.7:80');"
                    "    const liveDetOk = !!liveRow && liveRow.dataset.score === '77'"
                    "      && liveRow.textContent.indexOf('DE') >= 0 && liveRow.textContent.indexOf('ELITE') >= 0;"
                    "    const ok = els.statTotal.textContent === '5' && els.statLive.textContent === '1'"
                    "      && els.statStrong.textContent === '1' && els.statDead.textContent === '1'"
                    "      && els.livePaneCount.textContent === '1' && els.strongPaneCount.textContent === '1'"
                    "      && state.checkedCount === 2 && state.strongCount === 1 && liveDetOk;"
                    "    window.__nexusPush({total: 0, checked: 0, live: 0, dead: 0, strong: 0});"
                    "    return ok;"
                    "  } catch (e) { return 'ERR: ' + e.message; }"
                    "})(),"
                    "ready: window.__nexusReady === true,"
                    "b4: (function(){"
                    "  window.pywebview.api.select_local_file = async function(){ return {ok:true, path:'C:/fake/override.txt', lines:42}; };"
                    "  document.getElementById('btnSourceLocal').click();"
                    "  state.localFilePath = null;"
                    "  document.getElementById('btnBrowseFile').click();"
                    "  return 'pending';"
                    "})(),"
                    "v6js: (function(){"
                    "  applyLocalFile('C:/persist_test/proxies.txt', 7);"
                    "  return state.localFilePath === 'C:/persist_test/proxies.txt';"
                    "})(),"
                    "v6err: (function(){"
                    "  try { window.pywebview.api.save_settings(collectSettings()); return 'ok'; }"
                    "  catch (e) { return String(e).slice(0, 150); }"
                    "})(),"
                    "startBound: typeof getSelectedProviders === 'function',"
                    "pauseWorkers: (function(){"
                    "  setConfigDisabled(true);"
                    "  const lockedRun = els.threadsSlider.disabled && els.threadsNumber.disabled && els.dataWorkersInput.disabled;"
                    "  setWorkersDisabled(false);"
                    "  const unlockedPause = !els.threadsSlider.disabled && !els.threadsNumber.disabled && !els.dataWorkersInput.disabled;"
                    "  setConfigDisabled(false);"
                    "  return lockedRun && unlockedPause && typeof window.pywebview.api.set_workers === 'function';"
                    "})(),"
                    "runRace: (function(){"
                    "  state.activeRunId = 2; state.isRunning = true; state.isStopping = false;"
                    "  setStartButton('RUNNING...', 'loader', START_CLASS_DEFAULT, true);"
                    "  els.btnStop.disabled = false;"
                    "  window.__nexusFinish({run_id: 1, message: 'stale'});"
                    "  const ignoredStale = state.isRunning === true && !els.btnStop.disabled;"
                    "  state.isRunning = false; els.btnStop.disabled = true;"
                    "  setStartButton('START ENGINE', 'play', START_CLASS_DEFAULT, false);"
                    "  window.__nexusPush({run_id: 2, is_running: true, total: 10, checked: 2, live: 1, dead: 1});"
                    "  const healed = state.isRunning === true && !els.btnStop.disabled && els.btnStart.disabled;"
                    "  window.__nexusFinish({run_id: 2, message: 'done'});"
                    "  const finished = state.isRunning === false && !els.btnStart.disabled && els.btnStop.disabled;"
                    "  state.activeRunId = 0;"
                    "  return ignoredStale && healed && finished;"
                    "})(),"
                    "tier: (function(){"
                    "  try {"
                    "    state.capturedProxies = []; els.livePane.innerHTML = ''; els.strongPane.innerHTML = '';"
                    "    els.strongPane.appendChild(els.strongPlaceholder); els.strongPlaceholder.classList.remove('hidden');"
                    "    window.__nexusPush({total: 3, checked: 1, live: 1, dead: 0, strong: 0,"
                    "      lines: [['http://6.6.6.6:9999', 120, 'LIVE']]});"
                    "    const inLeft = !!proxyRowOf(els.livePane, 'http://6.6.6.6:9999');"
                    "    window.__nexusTierUpdate(['http://6.6.6.6:9999', 250]);"
                    "    const row = proxyRowOf(els.strongPane, 'http://6.6.6.6:9999');"
                    "    const goneFromLeft = !proxyRowOf(els.livePane, 'http://6.6.6.6:9999');"
                    "    const badgeOk = !!row && row.textContent.indexOf('[STRONG]') >= 0"
                    "      && row.textContent.indexOf('250ms') >= 0;"
                    "    const amberOk = !!row && row.querySelector('.proxy-text').className.indexOf('text-amber-400') >= 0;"
                    "    window.__nexusTierUpdate(['socks5://7.7.7.7:1080', 300]);"
                    "    const row2 = proxyRowOf(els.strongPane, 'socks5://7.7.7.7:1080');"
                    "    const rowsN = countProxyRows(els.strongPane);"
                    "    const cntOk = els.strongPaneCount.textContent === String(rowsN)"
                    "      && els.statStrong.textContent === String(rowsN);"
                    "    const phOk = els.strongPlaceholder.classList.contains('hidden');"
                    "    const dimOk = !els.strongPaneWrap.classList.contains('opacity-40');"
                    "    if (row) row.click();"
                    "    const flashOk = !!row && !row.querySelector('.copy-badge').classList.contains('hidden');"
                    "    const curOk = !!row && getComputedStyle(row).cursor === 'pointer';"
                    "    return JSON.stringify({inLeft: inLeft, goneFromLeft: goneFromLeft,"
                    "      badgeOk: badgeOk, amberOk: amberOk, has2: !!row2, rowsN: rowsN,"
                    "      cntOk: cntOk, phOk: phOk, dimOk: dimOk, flashOk: flashOk, curOk: curOk});"
                    "  } catch (e) { return JSON.stringify({ERR: String(e).slice(0, 200)}); }"
                    "})(),"
                    "sck: (function(){"
                    "  try {"
                    "    state.isRunning = true;"
                    "    window.__nexusPush({total: 10, checked: 10, live: 4, dead: 0, strong: 0, p2_done: 2, p2_total: 7});"
                    "    const labOk = els.checkingLabel.textContent === 'STRONG CHECKING';"
                    "    const subOk = els.checkingSub.textContent === '1MB DL/UL left';"
                    "    const valOk = els.statChecking.textContent === '5';"
                    "    const stOk = els.streamStatusText.textContent === 'STRONG TEST';"
                    "    window.__nexusPush({total: 10, checked: 10, live: 4, dead: 0, strong: 0, p2_done: 7, p2_total: 7});"
                    "    const doneValOk = els.statChecking.textContent === '0';"
                    "    state.isRunning = false;"
                    "    window.__nexusPush({total: 0, checked: 0, live: 0, dead: 0, strong: 0, p2_done: 0, p2_total: 0});"
                    "    const backOk = els.checkingLabel.textContent === 'Checking...'"
                    "      && els.checkingSub.textContent === 'Remaining targets';"
                    "    return JSON.stringify({labOk: labOk, subOk: subOk, valOk: valOk, stOk: stOk,"
                    "      doneValOk: doneValOk, backOk: backOk});"
                    "  } catch (e) { state.isRunning = false; return JSON.stringify({ERR: String(e).slice(0, 200)}); }"
                    "})(),"
                    "tel: (function(){"
                    "  try {"
                    "    state.isRunning = true;"
                    "    state.capturedProxies = []; els.livePane.innerHTML = ''; els.strongPane.innerHTML = '';"
                    "    els.strongPane.appendChild(els.strongPlaceholder); els.strongPlaceholder.classList.remove('hidden');"
                    "    window.__nexusPush({total: 12, checked: 12, live: 12, dead: 0, strong: 0,"
                    "      p2_done: 5, p2_total: 12, p2_failed: 3, p2_current: 'http://9.9.9.9:8080', p2_last: 'data_ul_http_403'});"
                    "    const t = els.p2Telemetry;"
                    "    const runOk = !t.classList.contains('hidden')"
                    "      && t.textContent.indexOf('Testing 1MB DL/UL: 5/12') >= 0"
                    "      && t.textContent.indexOf('Passed: 0') >= 0"
                    "      && t.textContent.indexOf('Failed: 3') >= 0"
                    "      && t.textContent.indexOf('http://9.9.9.9:8080') >= 0;"
                    "    window.__nexusPush({total: 12, checked: 12, live: 12, dead: 0, strong: 0,"
                    "      p2_done: 12, p2_total: 12, p2_failed: 12, p2_current: '', p2_last: 'data_dl_conn_reset'});"
                    "    const zeroOk = !t.classList.contains('hidden')"
                    "      && t.textContent.indexOf('Phase 2 Done: 0/12 passed 1MB test (12 failed)') >= 0;"
                    "    state.isRunning = false;"
                    "    window.__nexusPush({total: 0, checked: 0, live: 0, dead: 0, strong: 0, p2_done: 0,"
                    "      p2_total: 0, p2_failed: 0, p2_current: '', p2_last: ''});"
                    "    const offOk = t.classList.contains('hidden');"
                    "    return JSON.stringify({runOk: runOk, zeroOk: zeroOk, offOk: offOk});"
                    "  } catch (e) { state.isRunning = false; return JSON.stringify({ERR: String(e).slice(0, 200)}); }"
                    "})(),"
                    "s2r: (function(){"
                    "  try {"
                    "    state.capturedProxies = []; state.failedProxies = []; state.showOnlyWorking = false;"
                    "    els.livePane.innerHTML = ''; els.strongPane.innerHTML = '';"
                    "    els.strongPane.appendChild(els.strongPlaceholder); els.strongPlaceholder.classList.remove('hidden');"
                    "    window.__nexusTierUpdate(['http://11.11.11.11:80', 120, 'STRONG', '']);"
                    "    window.__nexusTierUpdate(['http://22.22.22.22:8080', 300, 'DATA_FAIL', 'dl_timeout']);"
                    "    const gold = proxyRowOf(els.strongPane, 'http://11.11.11.11:80');"
                    "    const red = proxyRowOf(els.strongPane, 'http://22.22.22.22:8080');"
                    "    const goldOk = !!gold && gold.textContent.indexOf('[STRONG]') >= 0"
                    "      && gold.querySelector('.proxy-text').className.indexOf('text-amber-400') >= 0;"
                    "    const redOk = !!red && red.textContent.indexOf('[FAIL: dl_timeout]') >= 0"
                    "      && red.querySelector('.proxy-text').className.indexOf('text-rose-400') >= 0"
                    "      && red.dataset.fail === '1';"
                    "    const leftOk = !proxyRowOf(els.livePane, 'http://11.11.11.11:80')"
                    "      && !proxyRowOf(els.livePane, 'http://22.22.22.22:8080');"
                    "    const cntOk = els.strongPaneCount.textContent === '1'"
                    "      && els.statStrong.textContent === '1' && els.strongFailCount.textContent === '1 fail';"
                    "    els.btnShowWorking.click();"
                    "    const onOk = state.showOnlyWorking === true && red.classList.contains('hidden')"
                    "      && !gold.classList.contains('hidden')"
                    "      && getComputedStyle(red).display === 'none'"
                    "      && getComputedStyle(gold).display !== 'none';"
                    "    els.btnShowWorking.click();"
                    "    const offOk2 = state.showOnlyWorking === false && !red.classList.contains('hidden');"
                    "    els.btnShowWorking.click();"
                    "    const filterOk = workingCopyList().indexOf('http://22.22.22.22:8080') < 0"
                    "      && workingCopyList().indexOf('http://11.11.11.11:80') >= 0;"
                    "    els.btnShowWorking.click();"
                    "    return JSON.stringify({goldOk: goldOk, redOk: redOk, leftOk: leftOk, cntOk: cntOk,"
                    "      onOk: onOk, offOk2: offOk2, filterOk: filterOk});"
                    "  } catch (e) { return JSON.stringify({ERR: String(e).slice(0, 200)}); }"
                    "})(),"
                    "qual: (function(){"
                    "  try {"
                    "    state.capturedProxies = []; state.failedProxies = []; state.showOnlyWorking = false;"
                    "    els.livePane.innerHTML = ''; els.strongPane.innerHTML = '';"
                    "    els.strongPane.appendChild(els.strongPlaceholder); els.strongPlaceholder.classList.remove('hidden');"
                    "    window.__nexusTierUpdate(['http://31.31.31.31:80', 90, 'STRONG', '',"
                    "      {score: 88, country: 'DE', anonymity: 'elite', sources_count: 1,"
                    "        dl_kbps: 1500, ul_kbps: 700}]);"
                    "    window.__nexusTierUpdate(['http://32.32.32.32:80', 60, 'STRONG', '',"
                    "      {score: 45, country: 'US', anonymity: 'anonymous', sources_count: 4,"
                    "        dl_kbps: 300, ul_kbps: 200}]);"
                    "    window.__nexusTierUpdate(['http://33.33.33.33:80', 500, 'DATA_FAIL', 'data_dl_timeout']);"
                    "    const r1 = proxyRowOf(els.strongPane, 'http://31.31.31.31:80');"
                    "    const r2 = proxyRowOf(els.strongPane, 'http://32.32.32.32:80');"
                    "    const best = els.strongPane.querySelector('[data-proxy]');"
                    "    const sorted = !!best && best.dataset.proxy === 'http://31.31.31.31:80';"
                    "    const scoreOk = !!r1 && r1.querySelector('.score-badge').textContent.indexOf('88') >= 0"
                    "      && !!r2 && r2.querySelector('.score-badge').textContent.indexOf('45') >= 0;"
                    "    const badgesOk = !!r1 && r1.textContent.indexOf('DE') >= 0"
                    "      && r1.textContent.indexOf('ELITE') >= 0"
                    "      && r1.textContent.indexOf('RARE') >= 0"
                    "      && r1.textContent.indexOf('1500K/s') >= 0"
                    "      && !!r2 && r2.textContent.indexOf('US') >= 0 && r2.textContent.indexOf('ANON') >= 0;"
                    "    const noOverlap = !!r1 && r1.scrollWidth <= r1.clientWidth + 2;"
                    "    return JSON.stringify({sorted: sorted, scoreOk: scoreOk, badgesOk: badgesOk, noOverlap: noOverlap});"
                    "  } catch (e) { return JSON.stringify({ERR: String(e).slice(0, 200)}); }"
                    "})(),"
                    "p2Btn: (function(){"
                    "  try {"
                    "    state.isRunning = true; state.isStopping = false; state.dataTestOn = true;"
                    "    state.dataPhaseRunning = false; state.p2Active = false; state.p2Total = 0; state.p2Done = 0; state.liveCount = 3;"
                    "    state._btnMode = ''; state._goldBtn = false;"
                    "    updateGoldStartButton();"
                    "    const skipLbl = document.getElementById('btnStartLabel').textContent;"
                    "    window.__nexusPush({total: 10, checked: 10, live: 3, dead: 7, strong: 0, p2_done: 1, p2_total: 3});"
                    "    const p2Lbl = document.getElementById('btnStartLabel').textContent;"
                    "    const svg = els.btnStart.querySelector('svg');"
                    "    const spinOk = !!svg && svg.classList.contains('animate-spin');"
                    "    const disabledOk = els.btnStart.disabled === true;"
                    "    state.isRunning = false; state.dataPhaseRunning = false; state.p2Active = false; state.p2Total = 0; state.p2Done = 0; state.dataTestOn = false;"
                    "    resetStartButton();"
                    "    return JSON.stringify({skipOk: skipLbl.indexOf('Start Data Test Now') >= 0,"
                    "      p2Ok: p2Lbl.indexOf('STRONG Test Running (1/3)') >= 0 && p2Lbl.indexOf('Start Data Test') < 0,"
                    "      spinOk: spinOk, disabledOk: disabledOk});"
                    "  } catch (e) { return JSON.stringify({ERR: String(e).slice(0, 200)}); }"
                    "})()"
                    "})"
                )
                try:
                    raw = window.evaluate_js(js)
                    result = raw if isinstance(raw, str) else json.dumps(raw)
                except Exception as e:
                    result = json.dumps({"EVAL_ERROR": str(e)})

                # b4: Browse click -> (stubbed) picker -> applyLocalFile path
                time.sleep(0.7)      # let the async stubbed pick resolve
                try:
                    b4_path = window.evaluate_js("state.localFilePath")
                    b4_ok = b4_path == "C:/fake/override.txt"
                except Exception as e:
                    b4_ok = f"ERR {e}"

                # v6: the picked local file must be present in settings.json
                time.sleep(1.2)      # land any pending save
                hydrated = api.load_settings()
                v6_ok = bool(hydrated.get("local_file_path"))

                # hydration round-trip: save -> reload page -> verify restored
                # (target preset/label, protocols, threads, timeout, scrape
                #  limit, providers, source mode + zero-scroll fit)
                try:
                    api.save_settings({"target_url": "https://example.com", "target_label": "Custom",
                                       "protocols": ["http"], "threads": 222, "timeout": 6,
                                       "scrape_limit": 777, "max_unlimited": False,
                                       "selected_providers": ["Proxifly", "Monosans"],
                                       "source_mode": "online"})
                    window.evaluate_js("location.reload()")
                    time.sleep(2.5)
                    hyd_raw = window.evaluate_js(
                        "JSON.stringify({"
                        "t: (typeof getTargetUrl === 'function') ? getTargetUrl() : null,"
                        "lbl: document.getElementById('targetBtnLabel').textContent,"
                        "proto: (typeof getSelectedProtocols === 'function') ? getSelectedProtocols() : [],"
                        "th: document.getElementById('threadsNumber').value,"
                        "to: document.getElementById('timeoutInput').value,"
                        "sl: (typeof getScrapeLimit === 'function') ? getScrapeLimit() : null,"
                        "provs: (typeof getSelectedProviders === 'function') ? getSelectedProviders() : [],"
                        "sm: state.sourceMode,"
                        "fit: (function(){ const ih = window.innerHeight;"
                        "  const s = document.getElementById('btnStart').getBoundingClientRect();"
                        "  const x = document.getElementById('btnStop').getBoundingClientRect();"
                        "  return (s.bottom <= ih && x.bottom <= ih && s.top >= 0); })(),"
                        "noscroll: document.body.scrollHeight <= window.innerHeight + 2,"
                        "fitdbg: (function(){ const ih = window.innerHeight;"
                        "  const s = document.getElementById('btnStart').getBoundingClientRect();"
                        "  const x = document.getElementById('btnStop').getBoundingClientRect();"
                        "  return JSON.stringify({ih: ih, sb: Math.round(s.bottom), xb: Math.round(x.bottom)}); })()})")
                    hyd = json.loads(hyd_raw) if isinstance(hyd_raw, str) else dict(hyd_raw or {})
                    hydrate_ok = (hyd.get("t") == "https://example.com"
                                  and "Custom" in str(hyd.get("lbl", ""))
                                  and hyd.get("proto") == ["http"]
                                  and str(hyd.get("th")) == "222"
                                  and str(hyd.get("to")) == "6"
                                  and hyd.get("sl") == 777
                                  and hyd.get("provs") == ["Proxifly", "Monosans"]
                                  and hyd.get("sm") == "online"
                                  and hyd.get("fit") is True
                                  and hyd.get("noscroll") is True)
                except Exception as e:
                    hydrate_ok = f"ERR {e}"

                # settings.json persistence round-trip (Python side)
                try:
                    payload = {"threads": 123, "protocols": ["http", "socks5"],
                               "target_url": "https://example.com", "target_label": "Custom"}
                    save_res = api.save_settings(payload)
                    loaded = api.load_settings()
                    persist_ok = (save_res.get("ok") is True
                                  and loaded.get("threads") == 123
                                  and loaded.get("protocols") == ["http", "socks5"]
                                  and loaded.get("target_label") == "Custom")
                    api.save_settings({})            # clear test artifacts
                except Exception as e:
                    persist_ok = f"ERR {e}"
                finally:
                    # Restore the owner's original settings.json so smoke never wipes it
                    try:
                        if orig_settings_bytes is not None:
                            tmp = SETTINGS_PATH.with_suffix(".json.tmp")
                            tmp.write_bytes(orig_settings_bytes)
                            os.replace(str(tmp), str(SETTINGS_PATH))
                    except Exception:
                        pass
                try:
                    data = json.loads(result) if isinstance(result, str) else dict(result)
                    data["persist"] = persist_ok
                    data["v6"] = v6_ok
                    data["b4"] = b4_ok
                    data["hydrate_ok"] = hydrate_ok
                    data["hydrate_detail"] = hyd if isinstance(hyd, dict) else str(hyd)
                    result = json.dumps(data)
                except Exception:
                    pass
                out_path = Path(os.environ.get("NEXUS_SMOKE_OUT", str(BASE_DIR / "data" / "smoke_result.txt")))
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(result, encoding="utf-8")
                try:
                    window.destroy()
                except Exception:
                    pass
            threading.Thread(target=verify, daemon=True).start()

    if not HTML_PATH.is_file():
        print(f"[X] GUI file not found: {HTML_PATH}")
        return 1

    icon_arg = str(ICON_PATH) if ICON_PATH.is_file() else None
    webview.start(on_loaded, http_server=True, icon=icon_arg)
    if SMOKE:
        out = Path(os.environ.get("NEXUS_SMOKE_OUT", str(BASE_DIR / "data" / "smoke_result.txt")))
        print(f"[i] smoke result: {out.read_text(encoding='utf-8') if out.is_file() else 'missing'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

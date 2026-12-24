# -*- coding: utf-8 -*-
"""Headless tests for the unified export pipeline (no dialogs, no network).

    .venv\\Scripts\\python.exe tests\\test_export.py

Covers: unified single-file write (protocol:// lines), STRONG-only filter,
empty-list error, str/tuple dialog normalization, broken last_export_dir
sanitization, tkinter fallback wiring, and last_export_dir persistence.
"""
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import desktop as desktop_module                       # noqa: E402  (desktop.pyw module)
from desktop import BackendApi, _safe_dialog_dir       # noqa: E402
from proxhunter.checker import Verdict                 # noqa: E402
from proxhunter.grabber import Proxy                   # noqa: E402


def _v(url: str, proto: str, tier: str = "LIVE", latency: int = 100):
    host, _, port = url.replace(f"{proto}://", "").rpartition(":")
    return Verdict(proxy=Proxy(host, int(port), proto), live=True,
                   tier=tier, latency_ms=latency)


def _make_api(tmp: Path, verdicts):
    engine = SimpleNamespace(verdicts=list(verdicts), state="done", _window=None,
                             controller=None)
    api = BackendApi(engine, SimpleNamespace())
    desktop_module.SETTINGS_PATH = tmp / "settings.json"
    if desktop_module.SETTINGS_PATH.exists():
        desktop_module.SETTINGS_PATH.unlink()
    return api


def _fake_dialog(path: str):
    return lambda start_dir: path


def test_safe_dialog_dir_fallback():
    valid = tempfile.mkdtemp()
    assert _safe_dialog_dir(valid) == valid
    assert Path(_safe_dialog_dir(None)).is_dir()
    assert Path(_safe_dialog_dir("")).is_dir()
    assert Path(_safe_dialog_dir("Z:\\definitely\\missing\\dir")).is_dir()


def test_export_all_writes_unified_protocol_lines():
    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            verdicts = [
                _v("http://1.2.3.4:8080", "http"),
                _v("socks5://5.6.7.8:1080", "socks5"),
                _v("http://9.9.9.9:3128", "http", tier="STRONG"),
            ]
            api = _make_api(Path(tmp), verdicts)
            out = Path(tmp) / "out" / "export.txt"
            res = api.export_proxies("all", dialog_fn=lambda start: str(out))
            assert res["ok"] is True and res["count"] == 3
            lines = out.read_text(encoding="utf-8").strip().splitlines()
            assert lines == ["http://1.2.3.4:8080", "socks5://5.6.7.8:1080",
                             "http://9.9.9.9:3128"]
            st = json.loads(desktop_module.SETTINGS_PATH.read_text(encoding="utf-8"))
            assert st["last_export_dir"] == str(out.parent)
    asyncio.run(run())


def test_export_strong_only():
    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            verdicts = [
                _v("http://1.2.3.4:8080", "http", tier="LIVE"),
                _v("socks5://5.6.7.8:1080", "socks5", tier="STRONG"),
                _v("http://9.9.9.9:3128", "http", tier="STRONG"),
            ]
            api = _make_api(Path(tmp), verdicts)
            out = Path(tmp) / "strong.txt"
            res = api.export_proxies("strong", dialog_fn=lambda start: str(out))
            assert res["ok"] is True and res["count"] == 2
            lines = out.read_text(encoding="utf-8").strip().splitlines()
            assert lines == ["socks5://5.6.7.8:1080", "http://9.9.9.9:3128"]
    asyncio.run(run())


def test_export_empty_list_error():
    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            api = _make_api(Path(tmp), [])
            res = api.export_proxies("all", dialog_fn=lambda start: str(Path(tmp) / "x.txt"))
            assert res["ok"] is False and res["count"] == 0
            assert "Nothing to export" in res["error"]
            assert not (Path(tmp) / "x.txt").exists()
    asyncio.run(run())


def test_dialog_result_normalization():
    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            # str return (SAVE_DIALOG legacy)
            api = _make_api(Path(tmp), [_v("http://1.2.3.4:80", "http")])
            out = Path(tmp) / "a.txt"
            res = api.export_proxies("all", dialog_fn=lambda start: str(out))
            assert res["ok"] is True and out.read_text(encoding="utf-8").startswith("http://")
            # tuple/list return (newer pywebview)
            out2 = Path(tmp) / "b.txt"
            res = api.export_proxies("all", dialog_fn=lambda start: (str(out2),))
            assert res["ok"] is True and out2.read_text(encoding="utf-8").startswith("http://")
    asyncio.run(run())


def test_txt_suffix_auto_appended():
    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            api = _make_api(Path(tmp), [_v("http://1.2.3.4:80", "http")])
            target = Path(tmp) / "no_ext"
            res = api.export_proxies("all", dialog_fn=lambda start: str(target))
            assert res["ok"] is True
            assert Path(str(target) + ".txt").read_text(encoding="utf-8").startswith("http://")
    asyncio.run(run())


def test_broken_last_export_dir_does_not_crash():
    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            api = _make_api(Path(tmp), [_v("http://1.2.3.4:80", "http")])
            # poison settings.json with a non-existent dir
            desktop_module.SETTINGS_PATH.write_text(
                json.dumps({"last_export_dir": "Q:\\no\\such\\dir"}), encoding="utf-8")
            out = Path(tmp) / "ok.txt"
            res = api.export_proxies("all", dialog_fn=lambda start: str(out))
            assert res["ok"] is True                       # broken dir never crashes
            st = json.loads(desktop_module.SETTINGS_PATH.read_text(encoding="utf-8"))
            assert st["last_export_dir"] == str(out.parent)
    asyncio.run(run())


def test_dialog_exception_triggers_fallback():
    """The real pywebview path fails (window missing) -> tkinter Save-As fallback."""
    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            api = _make_api(Path(tmp), [_v("http://1.2.3.4:80", "http")])
            calls = {"tk": 0}

            def fake_tk(start_dir, save_filename):
                calls["tk"] += 1
                return str(Path(tmp) / "fallback.txt")

            orig = desktop_module._tkinter_save_dialog
            desktop_module._tkinter_save_dialog = fake_tk
            try:
                res = api.export_proxies("all")            # no dialog_fn: real path
            finally:
                desktop_module._tkinter_save_dialog = orig
            assert res["ok"] is True and res["count"] == 1
            assert calls["tk"] == 1
            assert (Path(tmp) / "fallback.txt").read_text(encoding="utf-8").startswith("http://")
    asyncio.run(run())


if __name__ == "__main__":
    import json  # noqa: F401  (used inside tests via module namespace)
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"  PASS {fn.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL {fn.__name__}: {e}")
        except Exception as e:
            failed += 1
            print(f"  FAIL {fn.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)

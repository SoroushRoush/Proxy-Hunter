# -*- coding: utf-8 -*-
"""Offline tests for the real-time LiveWriter (update #1: unified line format).
pytest-compatible; also runnable directly:  py tests\\test_writer.py"""

import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proxhunter.checker import Verdict    # noqa: E402
from proxhunter.grabber import Proxy      # noqa: E402
from proxhunter.writer import LiveWriter  # noqa: E402


def _v(host, port, proto, reason=""):
    return Verdict(proxy=Proxy(host, port, proto), live=not reason, reason=reason)


def test_live_lines_are_protocol_prefixed():
    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            w = LiveWriter(Path(tmp), ["http", "socks4", "socks5"])
            await w.open()
            await w.write_live(_v("192.168.1.1", 8080, "http"))
            await w.write_live(_v("10.10.10.10", 1080, "socks5"))
            await w.write_live(_v("9.9.9.9", 4145, "socks4"))
            await w.close()
            assert (Path(tmp) / "live_http.txt").read_text() == "http://192.168.1.1:8080\n"
            assert (Path(tmp) / "live_socks5.txt").read_text() == "socks5://10.10.10.10:1080\n"
            assert (Path(tmp) / "live_socks4.txt").read_text() == "socks4://9.9.9.9:4145\n"
            assert w.counts == {"http": 1, "socks4": 1, "socks5": 1}
    asyncio.run(run())


def test_out_of_scope_proto_is_ignored():
    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            w = LiveWriter(Path(tmp), ["http"])
            await w.open()
            await w.write_live(_v("1.2.3.4", 8080, "http"))
            await w.write_live(_v("5.5.5.5", 1080, "socks5"))    # not in scope
            await w.close()
            assert (Path(tmp) / "live_http.txt").read_text() == "http://1.2.3.4:8080\n"
            assert w.total_written == 1
    asyncio.run(run())


def test_fresh_run_truncates():
    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            w = LiveWriter(Path(tmp), ["http"])
            await w.open()
            await w.write_live(_v("1.2.3.4", 8080, "http"))
            await w.close()
            # second run: fresh file, no mixing
            w2 = LiveWriter(Path(tmp), ["http"])
            await w2.open()
            await w2.write_live(_v("2.2.2.2", 3128, "http"))
            await w2.close()
            assert (Path(tmp) / "live_http.txt").read_text() == "http://2.2.2.2:3128\n"
    asyncio.run(run())


def test_verbose_dead_file():
    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            w = LiveWriter(Path(tmp), ["http"], verbose=True)
            await w.open()
            await w.write_dead(_v("6.6.6.6", 80, "http", reason="ConnectionTimeoutError"))
            await w.close()
            text = (Path(tmp) / "dead.txt").read_text()
            assert text == "http://6.6.6.6:80 ConnectionTimeoutError\n"
    asyncio.run(run())


def test_summary_written():
    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            w = LiveWriter(Path(tmp), ["http"])
            path = await w.write_summary({"result": {"live": 3}})
            import json

            assert json.loads(path.read_text())["result"]["live"] == 3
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

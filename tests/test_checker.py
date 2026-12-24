# -*- coding: utf-8 -*-
"""Offline unit tests for Checker helpers (trace parsing, anonymity verdicts).
pytest-compatible; also runnable directly:  py tests\\test_checker.py"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proxhunter.checker import (Verdict, classify_anonymity, is_target_success,  # noqa: E402
                                 is_waf_blocked, parse_trace, DATA_DL_URL,
                                 DATA_DL_BYTES, DATA_UL_URL)
from proxhunter.config import DEFAULT_TARGET, Settings, normalize_target_url  # noqa: E402
from proxhunter.grabber import Proxy  # noqa: E402


def test_parse_trace():
    kv = parse_trace("fl=abc\nip=1.2.3.4\nloc=DE\ncolo=FRA\ntls=TLSv1.3\n")
    assert kv["ip"] == "1.2.3.4" and kv["loc"] == "DE" and kv["colo"] == "FRA"
    assert kv["tls"] == "TLSv1.3"


def test_parse_trace_garbage():
    assert parse_trace("") == {}
    assert "ip" not in parse_trace("no equals here\n")


def test_anonymity_elite():
    assert classify_anonymity("5.5.5.5", "8.8.8.8", {}) == "elite"
    assert classify_anonymity("5.5.5.5", "8.8.8.8", None) == "elite"


def test_anonymity_anonymous():
    hdr = {"Via": "1.1 squid", "Host": "httpbin.org"}
    assert classify_anonymity("5.5.5.5", "8.8.8.8", hdr) == "anonymous"


def test_anonymity_transparent():
    hdr = {"X-Forwarded-For": "8.8.8.8, 1.1.1.1"}
    assert classify_anonymity("5.5.5.5", "8.8.8.8", hdr) == "transparent"
    assert classify_anonymity("8.8.8.8", "8.8.8.8", None) == "transparent"


def test_verdict_url():
    v = Verdict(proxy=Proxy("10.10.10.10", 1080, "socks5"), live=True, latency_ms=42)
    assert v.url == "socks5://10.10.10.10:1080"


def test_waf_statuses():
    assert is_waf_blocked(403) and is_waf_blocked(429) and is_waf_blocked(503)
    assert not is_waf_blocked(200) and not is_waf_blocked(204) and not is_waf_blocked(404)


def test_target_success_window():
    for s in (200, 204, 299):
        assert is_target_success(s)
    for s in (301, 400, 403, 429, 500, 503):
        assert not is_target_success(s)


def test_normalize_target_url():
    assert normalize_target_url("example.com") == "https://example.com"
    assert normalize_target_url("example.com/") == "https://example.com"
    assert normalize_target_url("http://x.com") == "http://x.com"
    assert normalize_target_url("https://httpbin.org/get") == "https://httpbin.org/get"
    assert normalize_target_url("   ") == DEFAULT_TARGET
    assert normalize_target_url(None) == DEFAULT_TARGET


def test_verdict_tier_default():
    v = Verdict(proxy=Proxy("1.2.3.4", 80, "http"), live=True)
    assert v.tier == "LIVE"
    v.tier = "STRONG"
    assert v.tier == "STRONG"


def test_data_test_consts():
    assert DATA_DL_BYTES == 1048576
    assert "__down" in DATA_DL_URL and "bytes=1048576" in DATA_DL_URL
    assert "__up" in DATA_UL_URL


def test_settings_data_fields():
    s = Settings(data_test_enabled=True, data_workers=25).validate()
    assert s.data_test_enabled is True and s.data_workers == 20
    s2 = Settings().validate()
    assert s2.data_test_enabled is False and s2.data_workers == 4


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

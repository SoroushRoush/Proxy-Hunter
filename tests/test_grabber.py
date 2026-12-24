# -*- coding: utf-8 -*-
"""Offline unit tests for the Grabber (parse/normalize/dedupe/providers/limit).
pytest-compatible; also runnable directly:  py tests\\test_grabber.py"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from proxhunter.config import Settings                                     # noqa: E402
from proxhunter.grabber import (FEEDS, PROVIDERS, Grabber, Proxy,          # noqa: E402
                                 _looks_like_feed_url, is_public_ip,
                                 normalize_proto, parse_geonode_json,
                                 parse_line, parse_monosans_json)


def test_plain_ip_port():
    p = parse_line("1.2.3.4:8080")
    assert p and p.host == "1.2.3.4" and p.port == 8080 and p.proto == "http"


def test_unstructured_line_regex():
    p = parse_line("  junk before 5.6.7.8:3128 trailing US elite # note")
    assert p and p.hostport == "5.6.7.8:3128"


def test_scheme_prefixes():
    assert parse_line("socks5://9.9.9.9:1080").proto == "socks5"
    assert parse_line("socks5h://9.9.9.9:1080").proto == "socks5"
    assert parse_line("socks4a://9.9.9.9:1080").proto == "socks4"
    assert parse_line("https://9.9.9.9:443").proto == "http"
    assert parse_line("http://9.9.9.9:3128").proto == "http"


def test_normalize_proto():
    assert normalize_proto(None, "socks4") == "socks4"
    assert normalize_proto(None, "mixed") == "http"
    assert normalize_proto(None, "https") == "http"
    assert normalize_proto("socks5", "http") == "socks5"
    assert normalize_proto("https", "http") == "http"


def test_bogon_rejected():
    for bad in ("127.0.0.1:80", "10.1.2.3:8080", "192.168.1.1:3128", "172.16.0.9:80",
                "169.254.1.1:80", "100.64.0.1:8080", "198.18.0.5:3128", "224.0.0.1:80",
                "0.0.0.0:80", "240.1.2.3:8080"):
        assert parse_line(bad) is None, bad
    assert not is_public_ip("::1")


def test_port_bounds():
    assert parse_line("1.2.3.4:99999") is None
    assert parse_line("1.2.3.4:0") is None
    assert parse_line("1.2.3.4:65535") is not None


def test_garbage_and_comments():
    assert parse_line("") is None
    assert parse_line("# comment") is None
    assert parse_line("// note") is None
    assert parse_line("not a proxy at all") is None
    assert parse_line("1.2.3.4") is None


def test_feed_url_detection():
    assert _looks_like_feed_url("https://raw.githubusercontent.com/x/y/main/http.txt")
    assert not _looks_like_feed_url("http://1.2.3.4:8080")
    assert not _looks_like_feed_url("1.2.3.4:8080")


def test_proxy_url_format():
    assert Proxy("1.2.3.4", 8080, "http").url == "http://1.2.3.4:8080"
    assert Proxy("10.10.10.10", 1080, "socks5").url == "socks5://10.10.10.10:1080"


def test_dedupe():
    g = Grabber(Settings())
    a = Proxy("1.2.3.4", 80, "http")
    assert g._register(a) is a
    assert g._register(Proxy("1.2.3.4", 80, "http")) is None
    assert g._register(Proxy("1.2.3.4", 80, "socks5")) is not None


def test_feed_registry_shape():
    assert len(FEEDS) >= 30
    assert len(PROVIDERS) >= 13
    for name in ("ProxyScrape", "Geonode", "Proxifly", "Monosans", "TheSpeedX",
                 "Clarketm", "Jetkai", "Hookzof", "Roosterkid", "HProxy",
                 "IPLocate", "GFPCom", "Maximilianfeix"):
        assert name in PROVIDERS, name
    labels = [f.label for f in FEEDS]
    assert len(labels) == len(set(labels)), "duplicate feed labels"
    for f in FEEDS:
        assert f.url.startswith("https://")
        assert f.proto in ("http", "https", "socks4", "socks5", "mixed")
        assert f.kind in ("text", "geonode_json", "monosans_json")


def test_provider_filter():
    g = Grabber(Settings(providers=["Monosans"]))
    wanted = [f for f in FEEDS if g._feed_wanted(f)]
    assert wanted, "no feeds matched"
    assert all(f.provider.lower() == "monosans" for f in wanted)
    assert len(wanted) == len([f for f in FEEDS if f.provider.lower() == "monosans"])
    # case-insensitive
    g2 = Grabber(Settings(providers=["MONOSANS"]))
    assert len([f for f in FEEDS if g2._feed_wanted(f)]) == len(wanted)


def test_provider_filter_none_means_all():
    g = Grabber(Settings(providers=None))
    assert all(g._feed_wanted(f) for f in FEEDS)


def test_parse_geonode_json():
    body = '{"data": [{"ip": "1.2.3.4", "port": "8080", "protocols": ["http", "socks4"]}, ' \
           '{"ip": "5.5.5.5", "port": "1080", "protocols": ["socks5"]}, {"bad": 1}]}'
    out = parse_geonode_json(body, "Geonode API")
    assert len(out) == 3
    protos = sorted(p.proto for p in out)
    assert protos == ["http", "socks4", "socks5"]


def test_parse_monosans_json():
    body = '{"http": ["1.2.3.4:8080"], "socks5": ["5.5.5.5:1080"], "unknown": ["9.9.9.9:1"]}'
    out = parse_monosans_json(body, "Monosans JSON")
    assert len(out) == 2
    assert {p.proto for p in out} == {"http", "socks5"}


def test_parse_monosans_json_array_format():
    body = (
        '[{"protocol": "http", "host": "1.2.3.4", "port": 8080, "username": null, "password": null},'
        ' {"protocol": "socks5", "host": "5.5.5.5", "port": 1080},'
        ' {"protocol": "http", "host": "6.6.6.6", "port": 3128, "username": "u", "password": "p"},'
        ' {"protocol": "http", "host": "127.0.0.1", "port": 80},'
        ' {"protocol": "ftp", "host": "7.7.7.7", "port": 21}]'
    )
    out = parse_monosans_json(body, "Monosans JSON")
    assert len(out) == 2
    assert {p.url for p in out} == {"http://1.2.3.4:8080", "socks5://5.5.5.5:1080"}


def test_scrape_limit_early_stop():
    async def run():
        settings = Settings(proto="all", scrape_limit=5)
        g = Grabber(settings)
        started = {"n": 0}

        async def fake_fetch(session, sem, feed):
            async with sem:                     # mimic real fetch: gate first,
                started["n"] += 1               # count only actual "network" fetches
                await asyncio.sleep(0.02)
                idx = started["n"]
                found = [Proxy(f"23.{idx}.0.{j + 1}", 8080 + j, "http") for j in range(3)]
                return feed.label, "ok", found

        g._fetch_one = fake_fetch          # monkeypatch: no network
        results = await g.gather(log=lambda m: None)
        assert len(results) == 5, f"expected exactly 5 uniques, got {len(results)}"
        assert g.stats["stopped_by_limit"] is True
        # in-flight tasks are cancelled while queued on the semaphore, so the
        # number of actual fetches must stay far below the total feed count
        assert started["n"] < len(FEEDS), (
            f"early stop did not skip feeds: {started['n']}/{len(FEEDS)} fetched")
    asyncio.run(run())


def test_no_limit_collects_everything():
    async def run():
        settings = Settings(proto="all")
        g = Grabber(settings)

        async def fake_fetch(session, sem, feed):
            return feed.label, "ok", [Proxy("23.9.9.9", 8080, "http")]

        g._fetch_one = fake_fetch
        results = await g.gather(log=lambda m: None)
        assert len(results) == 1                       # all feeds yield the same proxy
        assert g.stats["stopped_by_limit"] is False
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

# -*- coding: utf-8 -*-
"""Grabber: multi-provider proxy fetching, regex extraction, deduplication.

Providers are first-class: every feed belongs to a named provider, the UI/CLI
can select a subset, and scraping supports early-stop when ``scrape_limit``
unique proxies have been collected.

Feed kinds:
    text           raw lines (possibly unstructured) -> regex extraction
    geonode_json   Geonode API (paginated JSON, per-proxy protocols)
    monosans_json  monosans proxies.json ({"http": [...], "socks4": [...], ...})

Every parsed proxy carries its protocol; the canonical string form everywhere
is ``protocol://IP:PORT`` (``Proxy.url``).
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import aiohttp

from .config import Settings

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

GEONODE_URL = (
    "https://proxylist.geonode.com/api/proxy-list?limit=500&page={page}"
    "&sort_by=lastChecked&sort_type=desc"
)
GEONODE_MAX_PAGES = 3


@dataclass(frozen=True, slots=True)
class Feed:
    provider: str
    proto: str            # http | socks4 | socks5 | mixed
    label: str
    url: str
    kind: str = "text"    # text | geonode_json | monosans_json


# Provider registry (display order for the UI pills)
PROVIDERS: Tuple[str, ...] = (
    "ProxyScrape", "Geonode", "Proxifly", "Monosans", "TheSpeedX", "Clarketm",
    "Jetkai", "Hookzof", "Roosterkid", "HProxy", "IPLocate", "GFPCom",
    "Maximilianfeix", "Vakhov", "Hideip.me", "MMPX12", "Zevtyardt",
    # LIVE-probed additions 2026-11-28 (HTTP 200 + parsed lines confirmed):
    "ALIILAPRO", "Vann-Dev", "Anonym0usWork1221", "openproxylist.xyz",
    "rdavydov", "ShiftyTR", "prxchk", "spys.me", "proxylist.download",
)

FEEDS: Tuple[Feed, ...] = (
    # --- ProxyScrape -----------------------------------------------------
    Feed("ProxyScrape", "http",   "ProxyScrape HTTP",   "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=10000&country=all&ssl=all&anonymity=all"),
    Feed("ProxyScrape", "socks4", "ProxyScrape SOCKS4", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=socks4&timeout=10000&country=all"),
    Feed("ProxyScrape", "socks5", "ProxyScrape SOCKS5", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=socks5&timeout=10000&country=all"),
    Feed("ProxyScrape", "mixed",  "ProxyScrape ALL",    "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=all&timeout=10000&country=all"),
    Feed("ProxyScrape", "mixed",  "ProxyScrape ALL (cdn)", "https://cdn.jsdelivr.net/gh/proxyscrape/free-proxy-list@main/proxies/all/data.txt"),
    # --- Geonode (JSON API) ----------------------------------------------
    Feed("Geonode", "mixed", "Geonode API", GEONODE_URL, kind="geonode_json"),
    # --- Proxifly ----------------------------------------------------------
    Feed("Proxifly", "mixed", "Proxifly ALL",        "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/all/data.txt"),
    Feed("Proxifly", "mixed", "Proxifly ALL (cdn)",  "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/all/data.txt"),
    # --- Monosans ----------------------------------------------------------
    Feed("Monosans", "http",   "Monosans HTTP",   "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt"),
    Feed("Monosans", "socks4", "Monosans SOCKS4", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks4.txt"),
    Feed("Monosans", "socks5", "Monosans SOCKS5", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt"),
    Feed("Monosans", "mixed",  "Monosans ALL",    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/all.txt"),
    Feed("Monosans", "mixed",  "Monosans JSON",   "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies.json", kind="monosans_json"),
    # --- TheSpeedX ---------------------------------------------------------
    Feed("TheSpeedX", "http",   "TheSpeedX HTTP",   "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt"),
    Feed("TheSpeedX", "socks4", "TheSpeedX SOCKS4", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks4.txt"),
    Feed("TheSpeedX", "socks5", "TheSpeedX SOCKS5", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt"),
    # --- Clarketm / Jetkai / IPLocate (mixed raw lists) ---------------------
    Feed("Clarketm", "mixed", "Clarketm RAW", "https://raw.githubusercontent.com/clarketm/proxy-list/master/proxy-list-raw.txt"),
    Feed("Jetkai",   "mixed", "Jetkai TXT",   "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies.txt"),
    Feed("IPLocate", "mixed", "IPLocate ALL", "https://raw.githubusercontent.com/iplocate/free-proxy-list/main/all-proxies.txt"),
    # --- GFPCom (wiki-hosted raw lists) ------------------------------------
    Feed("GFPCom", "http",   "GFPCom HTTP",   "https://raw.githubusercontent.com/wiki/gfpcom/free-proxy-list/lists/http.txt"),
    Feed("GFPCom", "socks4", "GFPCom SOCKS4", "https://raw.githubusercontent.com/wiki/gfpcom/free-proxy-list/lists/socks4.txt"),
    Feed("GFPCom", "socks5", "GFPCom SOCKS5", "https://raw.githubusercontent.com/wiki/gfpcom/free-proxy-list/lists/socks5.txt"),
    # --- HProxy / Maximilianfeix --------------------------------------------
    Feed("HProxy", "socks4", "HProxy SOCKS4", "https://raw.githubusercontent.com/hproxy-com/free-proxy-list/main/socks4.txt"),
    Feed("HProxy", "socks5", "HProxy SOCKS5", "https://raw.githubusercontent.com/hproxy-com/free-proxy-list/main/socks5.txt"),
    Feed("Maximilianfeix", "socks5", "Maximilianfeix SOCKS5", "https://raw.githubusercontent.com/maximilianfeix/proxy-scraper/proxy-list/socks5.txt"),
    # LIVE-probed 2026-11-23 (200 OK; parsed 315/529/322 lines) — the https.txt
    # file carries EXPLICIT mixed scheme prefixes (socks4://, http://), so it
    # is registered "mixed" and per-line scheme override routes each proxy.
    Feed("Maximilianfeix", "http",   "Maximilianfeix HTTP",  "https://raw.githubusercontent.com/maximilianfeix/proxy-scraper/proxy-list/http.txt"),
    Feed("Maximilianfeix", "mixed",  "Maximilianfeix HTTPS (mixed)", "https://raw.githubusercontent.com/maximilianfeix/proxy-scraper/proxy-list/https.txt"),
    Feed("Maximilianfeix", "socks4", "Maximilianfeix SOCKS4", "https://raw.githubusercontent.com/maximilianfeix/proxy-scraper/proxy-list/socks4.txt"),
    # --- Hookzof / Roosterkid ------------------------------------------------
    Feed("Hookzof", "socks5", "Hookzof SOCKS5", "https://raw.githubusercontent.com/hookzof/socks5_list/master/proxy.txt"),
    Feed("Roosterkid", "https",  "Roosterkid HTTPS",  "https://raw.githubusercontent.com/roosterkid/openproxylist/main/HTTPS_RAW.txt"),
    Feed("Roosterkid", "socks4", "Roosterkid SOCKS4", "https://raw.githubusercontent.com/roosterkid/openproxylist/main/SOCKS4_RAW.txt"),
    Feed("Roosterkid", "socks5", "Roosterkid SOCKS5", "https://raw.githubusercontent.com/roosterkid/openproxylist/main/SOCKS5_RAW.txt"),
    # --- Extra providers (kept from the original registry) --------------------
    Feed("Vakhov", "http",   "Vakhov HTTP",   "https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/http.txt"),
    Feed("Vakhov", "socks4", "Vakhov SOCKS4", "https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/socks4.txt"),
    Feed("Vakhov", "socks5", "Vakhov SOCKS5", "https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/socks5.txt"),
    Feed("Hideip.me", "http",   "Hideip.me HTTP",   "https://raw.githubusercontent.com/zloi-user/hideip.me/main/http.txt"),
    Feed("Hideip.me", "https",  "Hideip.me HTTPS",  "https://raw.githubusercontent.com/zloi-user/hideip.me/main/https.txt"),
    Feed("Hideip.me", "socks4", "Hideip.me SOCKS4", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/socks4.txt"),
    Feed("Hideip.me", "socks5", "Hideip.me SOCKS5", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/socks5.txt"),
    Feed("MMPX12", "http",   "MMPX12 HTTP",   "https://raw.githubusercontent.com/mmpx12/proxy-list/master/http.txt"),
    Feed("MMPX12", "socks4", "MMPX12 SOCKS4", "https://raw.githubusercontent.com/mmpx12/proxy-list/master/socks4.txt"),
    Feed("MMPX12", "socks5", "MMPX12 SOCKS5", "https://raw.githubusercontent.com/mmpx12/proxy-list/master/socks5.txt"),
    Feed("Zevtyardt", "mixed", "Zevtyardt ALL", "https://raw.githubusercontent.com/zevtyardt/proxy-list/main/all.txt"),
    # --- LIVE-probed additions 2026-11-28 -----------------------------------
    Feed("ALIILAPRO", "http",   "ALIILAPRO HTTP",   "https://raw.githubusercontent.com/ALIILAPRO/Proxy/main/http.txt"),
    Feed("ALIILAPRO", "socks4", "ALIILAPRO SOCKS4", "https://raw.githubusercontent.com/ALIILAPRO/Proxy/main/socks4.txt"),
    Feed("ALIILAPRO", "socks5", "ALIILAPRO SOCKS5", "https://raw.githubusercontent.com/ALIILAPRO/Proxy/main/socks5.txt"),
    Feed("Anonym0usWork1221", "http",   "Anonym0usWork1221 HTTP",   "https://raw.githubusercontent.com/Anonym0usWork1221/Free-Proxies/main/proxy_files/http_proxies.txt"),
    Feed("Anonym0usWork1221", "socks4", "Anonym0usWork1221 SOCKS4", "https://raw.githubusercontent.com/Anonym0usWork1221/Free-Proxies/main/proxy_files/socks4_proxies.txt"),
    Feed("Anonym0usWork1221", "socks5", "Anonym0usWork1221 SOCKS5", "https://raw.githubusercontent.com/Anonym0usWork1221/Free-Proxies/main/proxy_files/socks5_proxies.txt"),
    Feed("Vann-Dev", "http",   "Vann-Dev HTTP",   "https://raw.githubusercontent.com/Vann-Dev/proxy-list/main/proxies/http.txt"),
    Feed("Vann-Dev", "socks4", "Vann-Dev SOCKS4", "https://raw.githubusercontent.com/Vann-Dev/proxy-list/main/proxies/socks4.txt"),
    Feed("Vann-Dev", "socks5", "Vann-Dev SOCKS5", "https://raw.githubusercontent.com/Vann-Dev/proxy-list/main/proxies/socks5.txt"),
    Feed("openproxylist.xyz", "http",   "openproxylist.xyz HTTP",   "https://openproxylist.xyz/http.txt"),
    Feed("openproxylist.xyz", "socks4", "openproxylist.xyz SOCKS4", "https://openproxylist.xyz/socks4.txt"),
    Feed("openproxylist.xyz", "socks5", "openproxylist.xyz SOCKS5", "https://openproxylist.xyz/socks5.txt"),
    Feed("rdavydov", "http",   "rdavydov HTTP",   "https://raw.githubusercontent.com/rdavydov/proxy-list/main/proxies/http.txt"),
    Feed("rdavydov", "socks4", "rdavydov SOCKS4", "https://raw.githubusercontent.com/rdavydov/proxy-list/main/proxies/socks4.txt"),
    Feed("rdavydov", "socks5", "rdavydov SOCKS5", "https://raw.githubusercontent.com/rdavydov/proxy-list/main/proxies/socks5.txt"),
    Feed("ShiftyTR", "http",   "ShiftyTR HTTP",   "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/http.txt"),
    Feed("ShiftyTR", "https",  "ShiftyTR HTTPS",  "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/https.txt"),
    Feed("ShiftyTR", "socks4", "ShiftyTR SOCKS4", "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/socks4.txt"),
    Feed("ShiftyTR", "socks5", "ShiftyTR SOCKS5", "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/socks5.txt"),
    Feed("prxchk", "http",   "prxchk HTTP",   "https://raw.githubusercontent.com/prxchk/proxy-list/main/http.txt"),
    Feed("prxchk", "socks4", "prxchk SOCKS4", "https://raw.githubusercontent.com/prxchk/proxy-list/main/socks4.txt"),
    Feed("prxchk", "socks5", "prxchk SOCKS5", "https://raw.githubusercontent.com/prxchk/proxy-list/main/socks5.txt"),
    Feed("spys.me", "http",   "spys.me HTTP",   "https://spys.me/proxy.txt"),
    Feed("spys.me", "socks5", "spys.me SOCKS5", "https://spys.me/socks.txt"),
    Feed("proxylist.download", "http",   "proxylist.download HTTP",   "https://www.proxy-list.download/api/v1/get?type=http"),
    Feed("proxylist.download", "socks4", "proxylist.download SOCKS4", "https://www.proxy-list.download/api/v1/get?type=socks4"),
)

# Scheme prefixes on a line override the feed label. Longest first.
_SCHEMES: Tuple[Tuple[str, str], ...] = (
    ("socks4a://", "socks4"),
    ("socks5h://", "socks5"),
    ("socks5://", "socks5"),
    ("socks4://", "socks4"),
    ("socks://", "socks5"),
    ("https://", "http"),
    ("http://", "http"),
)

# IP:PORT with guards against matching inside longer numbers or versions.
IP_PORT_RE = re.compile(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3}):(\d{1,5})(?!\d)")

# Non-routable / special ranges never useful as exit nodes.
_BOGON_NETS = tuple(
    ipaddress.ip_network(n) for n in (
        "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
        "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.168.0.0/16",
        "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4",
    )
)


@dataclass(frozen=True, slots=True)
class Proxy:
    host: str
    port: int
    proto: str            # http | socks4 | socks5
    source: str = ""
    # Rarity signal: how many distinct sources/providers list this host:port.
    # 1 = listed by a single provider (rare / "fresh"), higher = widely listed.
    # Populated at grab time via dataclasses.replace (frozen-safe).
    sources_count: int = 1

    @property
    def hostport(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def url(self) -> str:
        """Canonical self-describing form: protocol://IP:PORT."""
        return f"{self.proto}://{self.hostport}"


def is_public_ip(host: str) -> bool:
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if addr.version != 4:
        return False
    return not any(addr in net for net in _BOGON_NETS)


def normalize_proto(line_proto: Optional[str], feed_proto: str) -> str:
    """Resolve a line's protocol from an explicit scheme or the feed label."""
    if line_proto:
        proto = line_proto
    elif feed_proto in ("http", "socks4", "socks5"):
        proto = feed_proto
    else:  # "https" and "mixed" default to http (checked via CONNECT)
        proto = "http"
    return {"https": "http"}.get(proto, proto)


def parse_line(line: str, default_proto: str = "http", source: str = "") -> Optional[Proxy]:
    """Regex-extract one proxy from a raw (possibly unstructured) line."""
    s = line.strip()
    if not s or s.startswith(("#", "//")):
        return None
    s = s.split("#", 1)[0].strip()
    if not s:
        return None
    token = s.split()[0]
    proto: Optional[str] = None
    low = token.lower()
    for prefix, p in _SCHEMES:
        if low.startswith(prefix):
            proto = p
            token = token[len(prefix):]
            break
    m = IP_PORT_RE.search(token)
    if m is None:
        # Unstructured line: fall back to the whole line for maximum yield.
        rest = s
        if proto is None:
            rest_low = rest.lower()
            for prefix, p in _SCHEMES:
                if rest_low.startswith(prefix):
                    proto = p
                    rest = rest[len(prefix):]
                    break
        m = IP_PORT_RE.search(rest)
        if m is None:
            return None
    host, port_s = m.group(1), m.group(2)
    try:
        port = int(port_s)
    except ValueError:
        return None
    if not (1 <= port <= 65535) or not is_public_ip(host):
        return None
    return Proxy(host, port, normalize_proto(proto, default_proto), source)


def _looks_like_feed_url(url: str) -> bool:
    """A local-file line that is itself a feed URL (not a scheme://ip:port proxy)."""
    if not url.lower().startswith(("http://", "https://")):
        return False
    rest = re.sub(r"^[a-z]+://", "", url, flags=re.I)
    return IP_PORT_RE.search(rest.split("/")[0]) is None


def parse_geonode_json(text: str, source: str) -> List[Proxy]:
    """Geonode API: {"data": [{"ip": .., "port": .., "protocols": [..]}, ...]}."""
    out: List[Proxy] = []
    try:
        data = json.loads(text).get("data") or []
    except Exception:
        return out
    for item in data:
        if not isinstance(item, dict):
            continue
        host = str(item.get("ip", "")).strip()
        try:
            port = int(str(item.get("port", "")).strip())
        except ValueError:
            continue
        for proto in item.get("protocols") or []:
            proto = str(proto).lower()
            if proto not in ("http", "socks4", "socks5"):
                continue
            out.append(Proxy(host, port, proto, source))
    return out


def parse_monosans_json(text: str, source: str) -> List[Proxy]:
    """monosans proxies.json — supports both the current array-of-objects
    format ([{"protocol": .., "host": .., "port": .., ...}]) and the legacy
    dict format ({"http": ["ip:port", ...], "socks4": [...], ...})."""
    out: List[Proxy] = []
    try:
        data = json.loads(text)
    except Exception:
        return out
    if isinstance(data, list):
        proto_map = {
            "https": "http", "socks": "socks5",
            "socks5h": "socks5", "socks4a": "socks4",
        }
        for item in data:
            if not isinstance(item, dict):
                continue
            if item.get("username") or item.get("password"):
                continue
            raw_proto = str(item.get("protocol", "")).strip().lower()
            proto = proto_map.get(raw_proto, raw_proto)
            if proto not in ("http", "socks4", "socks5"):
                continue
            host = str(item.get("host", "")).strip()
            try:
                port = int(item.get("port"))
            except (TypeError, ValueError):
                continue
            if not (1 <= port <= 65535) or not is_public_ip(host):
                continue
            out.append(Proxy(host, port, proto, source))
        return out
    if not isinstance(data, dict):
        return out
    for proto_key, entries in data.items():
        proto = {"https": "http"}.get(str(proto_key).lower(), str(proto_key).lower())
        if proto not in ("http", "socks4", "socks5") or not isinstance(entries, list):
            continue
        for entry in entries:
            parsed = parse_line(str(entry), default_proto=proto, source=source)
            if parsed:
                out.append(parsed)
    return out


class Grabber:
    """Fetch feeds and local lists concurrently, regex-extract, dedupe,
    filter by provider/protocol, and optionally early-stop at scrape_limit."""

    def __init__(self, settings: Settings):
        self.settings = settings
        selected = getattr(settings, "providers", None)
        self._selected: Optional[Set[str]] = (
            {p.lower() for p in selected} if selected else None
        )
        self._limit: Optional[int] = getattr(settings, "scrape_limit", None)
        self._seen: Set[Tuple[str, int, str]] = set()
        # Rarity tracking: key -> set of source labels that listed it.
        # Ported across providers the same host:port counts as common, NOT
        # rare — a proxy listed by 1 provider is the most "unused" candidate.
        self._sources: Dict[Tuple[str, int, str], Set[str]] = {}
        self.stats = {
            "raw_lines": 0, "parsed": 0, "duplicates": 0, "filtered": 0,
            "feeds_ok": 0, "feeds_failed": 0, "feeds_skipped": 0,
            "stopped_by_limit": False,
        }
        self.feed_report: List[Tuple[str, str, int]] = []

    # ------------------------------------------------------------------
    def _register(self, proxy: Proxy) -> Optional[Proxy]:
        key = (proxy.host, proxy.port, proxy.proto)
        src = proxy.source or "?"
        seen_src = self._sources.setdefault(key, set())
        seen_src.add(src)
        if key in self._seen:
            # Duplicate: still record the additional source so the FIRST
            # instance already returned carries an up-to-date rarity count.
            self.stats["duplicates"] += 1
            return None
        self._seen.add(key)
        n = len(seen_src)
        if n == 1 and proxy.sources_count == 1:
            return proxy                      # identity preserved for singles
        return replace(proxy, sources_count=n)

    def rarity_of(self, proxy: Proxy) -> int:
        """How many distinct sources listed this proxy's host:port/proto."""
        return len(self._sources.get((proxy.host, proxy.port, proxy.proto), ()))

    def _feed_wanted(self, feed: Feed) -> bool:
        if self._selected is not None and feed.provider.lower() not in self._selected:
            return False
        f = self.settings.proto
        if f == "all":
            return True
        if f == "http":
            return feed.proto in ("http", "https", "mixed")
        return feed.proto in (f, "mixed")

    # ------------------------------------------------------------------
    async def _fetch_one(
        self, session: aiohttp.ClientSession, sem: asyncio.Semaphore, feed: Feed,
    ) -> Tuple[str, str, List[Proxy]]:
        if not self._feed_wanted(feed):
            return feed.label, "skip", []
        try:
            async with sem:
                if feed.kind == "geonode_json":
                    found = await self._fetch_geonode(session, sem, feed)
                    return feed.label, "ok", self._postfilter(found)
                async with session.get(feed.url, timeout=aiohttp.ClientTimeout(total=25)) as resp:
                    if resp.status != 200:
                        return feed.label, f"HTTP {resp.status}", []
                    body = await resp.text()
        except Exception as e:
            return feed.label, type(e).__name__, []

        if feed.kind == "monosans_json":
            return feed.label, "ok", self._postfilter(parse_monosans_json(body, feed.label))

        default = "http" if feed.proto in ("http", "https", "mixed") else feed.proto
        found: List[Proxy] = []
        for line in body.splitlines():
            self.stats["raw_lines"] += 1
            parsed = parse_line(line, default_proto=default, source=feed.label)
            if parsed is None:
                continue
            self.stats["parsed"] += 1
            found.append(parsed)
        return feed.label, "ok", self._postfilter(found)

    def _postfilter(self, proxies: List[Proxy]) -> List[Proxy]:
        """Apply the --proto filter (provider filtering already happened)."""
        f = self.settings.proto
        if f == "all":
            return proxies
        out = []
        for p in proxies:
            if p.proto == f:
                out.append(p)
            else:
                self.stats["filtered"] += 1
        return out

    async def _fetch_geonode(
        self, session: aiohttp.ClientSession, sem: asyncio.Semaphore, feed: Feed,
    ) -> List[Proxy]:
        """Paginated Geonode API (bounded pages)."""
        found: List[Proxy] = []
        for page in range(1, GEONODE_MAX_PAGES + 1):
            async with sem:
                async with session.get(
                    feed.url.format(page=page), timeout=aiohttp.ClientTimeout(total=25)
                ) as resp:
                    if resp.status != 200:
                        break
                    body = await resp.text()
            page_proxies = parse_geonode_json(body, feed.label)
            self.stats["raw_lines"] += len(page_proxies)
            self.stats["parsed"] += len(page_proxies)
            found.extend(page_proxies)
            if len(page_proxies) < 400:      # short page -> no more data
                break
        return found

    async def _load_local_file(
        self, session: aiohttp.ClientSession, sem: asyncio.Semaphore, path: Path,
    ) -> List[Proxy]:
        """Bring-your-own-proxies: ip:port / scheme://ip:port / unstructured lines.
        Lines that are feed URLs themselves are fetched as extra feeds.
        Local lists are NOT subject to scrape_limit."""
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError as e:
            self.feed_report.append((f"local:{path.name}", f"read error: {e.strerror}", 0))
            return []

        default = "http" if self.settings.proto == "all" else self.settings.proto
        proxies: List[Proxy] = []
        feed_urls: List[str] = []
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith(("#", "//")):
                continue
            if _looks_like_feed_url(s):
                feed_urls.append(s)
                continue
            self.stats["raw_lines"] += 1
            parsed = parse_line(s, default_proto=default, source=f"local:{path.name}")
            if parsed is None:
                continue
            self.stats["parsed"] += 1
            proxies.append(parsed)

        for url in feed_urls:
            label, status, extra = await self._fetch_one(
                session, sem, Feed("local", "mixed", f"local:{path.name}", url)
            )
            if status == "ok":
                proxies.extend(self._postfilter(extra))

        self.feed_report.append((f"local:{path.name}", "ok", len(proxies)))
        return proxies

    # ------------------------------------------------------------------
    async def gather(self, log=print) -> List[Proxy]:
        """Fetch everything, dedupe, return the unique proxy list.

        With ``scrape_limit`` set, stops collecting as soon as that many UNIQUE
        feed proxies are registered (remaining in-flight feeds are cancelled)
        and returns the batch immediately.
        """
        sem = asyncio.Semaphore(12)                      # bounded feed downloads
        connector = aiohttp.TCPConnector(limit=16, ttl_dns_cache=300)
        results: List[Proxy] = []

        async with aiohttp.ClientSession(
            connector=connector, headers={"User-Agent": UA}
        ) as session:
            # Local lists first (not subject to scrape_limit)
            for path in (self.settings.input_files or []):
                for p in await self._load_local_file(session, sem, path):
                    registered = self._register(p)
                    if registered:
                        results.append(registered)

            wanted = [f for f in FEEDS]
            tasks = [asyncio.ensure_future(self._fetch_one(session, sem, f)) for f in wanted]
            stopped = False
            for fut in asyncio.as_completed(tasks):
                label, status, found = await fut
                if status == "skip":
                    self.stats["feeds_skipped"] += 1
                    continue
                self.feed_report.append((label, status, len(found)))
                if status == "ok":
                    self.stats["feeds_ok"] += 1
                    if log:
                        log(f"  [grab] {label:<26} {len(found):>6}")
                else:
                    self.stats["feeds_failed"] += 1
                    if log:
                        log(f"  [grab] {label:<26} FAILED ({status})")
                for p in found:
                    if self._limit and len(results) >= self._limit:
                        break
                    registered = self._register(p)
                    if registered:
                        results.append(registered)
                if self._limit and len(results) >= self._limit:
                    for t in tasks:
                        if not t.done():
                            t.cancel()
                    self.stats["stopped_by_limit"] = True
                    stopped = True
                    if log:
                        log(f"  [grab] scrape_limit {self._limit} reached — stopped collecting")
                    break

        if log:
            note = f", limit-stop at {self._limit}" if stopped else ""
            log(f"  [grab] unique: {len(results)}  "
                f"(dupes {self.stats['duplicates']}, filtered {self.stats['filtered']}, "
                f"feeds ok {self.stats['feeds_ok']}/{self.stats['feeds_ok'] + self.stats['feeds_failed']}"
                f"{note})")

        # Final rarity pass: every result carries how many distinct sources
        # (providers) listed its host:port/proto — 1 means rare/less-used.
        results = [replace(p, sources_count=self.rarity_of(p)) for p in results]

        # Interleave by protocol so --limit samples cover all protocols evenly.
        by_proto: Dict[str, List[Proxy]] = {}
        for p in results:
            by_proto.setdefault(p.proto, []).append(p)
        interleaved: List[Proxy] = []
        max_len = max((len(v) for v in by_proto.values()), default=0)
        for i in range(max_len):
            for proto in ("http", "socks5", "socks4"):
                lst = by_proto.get(proto, [])
                if i < len(lst):
                    interleaved.append(lst[i])
        return interleaved

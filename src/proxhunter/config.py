# -*- coding: utf-8 -*-
"""Configuration: CLI arguments -> validated Settings dataclass."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from . import APP_NAME, __version__

# src/proxhunter/config.py -> parents[2] == project root
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "output"

PROTOCOLS = ("http", "socks4", "socks5")

# Primary check target: fast, stable, no rate limiting; exposes exit IP + geo.
DEFAULT_TARGET = "https://1.1.1.1/cdn-cgi/trace"
# Liveness fallback: 204 with a tiny body (rejects captive portals).
FALLBACK_TARGET = "https://www.google.com/generate_204"
# Header-echo judge for anonymity classification (proxy-revealing headers).
JUDGE_URL = "https://httpbin.org/get"


def normalize_target_url(url: str) -> str:
    """Auto-prepend https:// to bare domains; empty -> default target."""
    url = (url or "").strip()
    if not url:
        return DEFAULT_TARGET
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    return url.rstrip("/")


@dataclass(slots=True)
class Settings:
    proto: str = "all"                       # all | http | socks4 | socks5
    workers: int = 500                       # bounded to 1..1000
    timeout: float = 4.0                     # per-request, seconds (2..15)
    target: str = DEFAULT_TARGET
    fallback_target: str = FALLBACK_TARGET
    limit: int = 0                           # check only first N (0 = all)
    output_dir: Path = DEFAULT_OUTPUT_DIR
    input_files: List[Path] = field(default_factory=list)   # local raw proxy lists / feed URLs
    providers: Optional[List[str]] = None    # provider allow-list (None = all)
    scrape_limit: Optional[int] = None       # stop scraping after N uniques (None = unlimited)
    data_test_enabled: bool = False          # optional Phase 2: 1MB DL/UL -> STRONG tier
    data_workers: int = 4                    # phase-2 pool, 1..20 (4 keeps the bar moving)
    grab_only: bool = False                  # fetch + dedupe + stats, no checking
    verbose: bool = False

    def validate(self) -> "Settings":
        if self.proto not in ("all", *PROTOCOLS):
            raise ValueError(f"invalid --proto {self.proto!r}")
        self.workers = max(1, min(int(self.workers), 1000))
        self.timeout = max(2.0, min(float(self.timeout), 15.0))
        self.limit = max(0, int(self.limit))
        self.target = normalize_target_url(self.target)
        self.output_dir = Path(self.output_dir)
        self.input_files = [Path(p) for p in self.input_files]
        if self.providers:
            self.providers = [str(p) for p in self.providers]
        if self.scrape_limit is not None:
            self.scrape_limit = max(1, int(self.scrape_limit))
        self.data_test_enabled = bool(self.data_test_enabled)
        self.data_workers = max(1, min(int(self.data_workers), 20))
        return self

    @property
    def protocols(self) -> List[str]:
        """Concrete protocols to check (expanded from `proto`)."""
        return list(PROTOCOLS) if self.proto == "all" else [self.proto]


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog=APP_NAME.lower(),
        description=f"{APP_NAME} v{__version__} — async proxy grabber & checker "
                    "(P = pause/resume, S or Ctrl+C = graceful stop)",
    )
    ap.add_argument("--proto", default="all",
                    choices=["all", *PROTOCOLS],
                    help="what to check (default: all)")
    ap.add_argument("--workers", "--threads", "--bots", dest="workers", type=int,
                    default=500, help="concurrent checkers (semaphore limit), 1..1000 "
                                      "(default: 500) — aliases: --threads, --bots")
    ap.add_argument("--timeout", type=float, default=4.0,
                    help="per-request timeout seconds, 2..15 (default: 4.0)")
    ap.add_argument("--target", default=DEFAULT_TARGET,
                    help="primary check endpoint (default: Cloudflare trace)")
    ap.add_argument("--limit", type=int, default=0,
                    help="check only the first N fetched (0 = all)")
    ap.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR),
                    help=f"directory for live_*.txt (default: {DEFAULT_OUTPUT_DIR})")
    ap.add_argument("--input-file", action="append", default=[], metavar="FILE",
                    help="local raw proxy list(s) sent straight to the checker: "
                         "ip:port, scheme://ip:port or unstructured lines; lines that are "
                         "feed URLs are fetched as extra feeds; repeatable")
    ap.add_argument("--providers", default=None, metavar="P1,P2",
                    help="comma-separated provider allow-list (e.g. Monosans,Proxifly); "
                         "default: all providers")
    ap.add_argument("--scrape-limit", type=int, default=None, metavar="N",
                    help="stop scraping once N unique proxies collected (default: unlimited)")
    ap.add_argument("--grab-only", action="store_true",
                    help="fetch feeds + dedupe + print stats, then exit (no checking)")
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="log dead proxies with reasons too")
    ap.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    return ap


def parse_args(argv: Optional[List[str]] = None) -> Settings:
    args = build_parser().parse_args(argv)
    return Settings(
        proto=args.proto,
        workers=args.workers,
        timeout=args.timeout,
        target=args.target,
        limit=args.limit,
        output_dir=Path(args.output_dir),
        input_files=[Path(p) for p in args.input_file],
        providers=[p.strip() for p in args.providers.split(",") if p.strip()] if args.providers else None,
        scrape_limit=args.scrape_limit if args.scrape_limit and args.scrape_limit > 0 else None,
        grab_only=args.grab_only,
        verbose=args.verbose,
    ).validate()

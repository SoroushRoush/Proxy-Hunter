<p align="center">
  <img src="gui/icon.png" width="96" alt="ProxHunter logo">
</p>

# ProxHunter

**[English](README.md)** | **[نسخه فارسی](README.fa.md)**

Self-contained Windows desktop application (`pywebview` + `asyncio`) that collects public proxies from **69 feeds across 26 providers** (or your own local `.txt` lists), validates them in two phases, scores them, and lets you copy or export the best working ones in real time.

---

## Features

- **Multi-provider scraper** — 26 named providers / 69 feeds (HTTP, HTTPS, SOCKS4, SOCKS5, JSON APIs, and GitHub raw lists) with a collapsible provider selector, `ALL PROVIDERS` toggle, scrape limit, and `MAX (Unlimited)` option.
- **Local `.txt` mode** — native OS file picker accepting `ip:port`, `protocol://ip:port`, or unstructured lines (persists across restarts and applies on the next `START`).
- **Custom check target** — default Google `generate_204` preset plus a Custom URL input (`https://` prepended automatically). WAF responses (`403` / `429` / `503`) are classified as Dead/Blocked, never Live.
- **Phase 1 — Liveness & Anonymity (`LIVE`)** — bounded async checking with strict per-proxy walls (`timeout + 1.0 s`) so tarpit proxies can never stall the batch, plus header-echo anonymity classification (`ELITE` / `ANON` / `TRANS`).
- **Phase 2 — Real Data Transfer Test (`STRONG` / `DATA_FAIL`)** — optional sequential **1 MB download + 1 MB upload** test on `LIVE` proxies (Cloudflare primary + CacheFly/httpbin fallback). `DATA_FAIL` rows appear in rose in the right pane and are excluded from `Copy All` and `Export Strong`.
- **Quality score & rarity** — composite `0–95` score combining speed, latency, anonymity, protocol (`socks5` > `socks4` > `http`), and rarity (`sources_count`: how many feed labels listed the same proxy). Results in the gold pane are sorted best-first.
- **Instant controls & dynamic resizing** — instant `PAUSE` / `RESUME` / `STOP` (including cancelling during feed grabbing), a gold skip button (`Start Data Test Now`) to jump to Phase 2 early, and live **`Threads` / `Data Workers` resizing while paused** (applied on `RESUME`).
- **Two-pane non-overlapping console** — compact rows with click-to-copy, `Copy All` (working only), `Show Only Working` filter, `Export All Live`, and `Export Strong` (native Save-As dialog remembering the last folder).
- **Persistent settings** — saved atomically to `settings.json` and restored on launch.

---

## Quick Start

### Run from source (Windows)

```bat
run.bat
```

On first run, `run.bat` automatically creates a local `.venv`, installs dependencies from `requirements.txt`, and launches the desktop GUI with no black console window. Double-clicking `desktop.pyw` works the same way once `.venv` exists.

For debug output with a console window:

```bat
.venv\Scripts\python.exe desktop.pyw
```

### Build a standalone `.exe`

```bat
build.bat
```

`build.bat` installs PyInstaller into `.venv` if needed and produces:

```
dist\ProxHunter.exe
```

When run as an `.exe`, `settings.json`, `output\`, and `data\` are stored right next to the executable.

---

## Output Files

| Path | Description |
|---|---|
| `output\live_http.txt` | Real-time `LIVE` / `STRONG` HTTP proxies (`http://IP:PORT`), truncated at every `START`. |
| `output\live_socks4.txt` | Real-time SOCKS4 results (`socks4://IP:PORT`). |
| `output\live_socks5.txt` | Real-time SOCKS5 results (`socks5://IP:PORT`). |
| `settings.json` | Persisted UI configuration (auto-saved, gitignored). |
| `data\phase2_debug.log` | Rolling Phase-2 transfer attempt log (rotates at 512 KB). |
| `data\p2_trace.log` | Rolling Phase-2 pipeline trace log (rotates at 512 KB). |

---

## Project Layout

```
desktop.pyw             Entry point: pywebview window, UiBridge, Engine, BackendApi, smoke test
gui/index.html          Single-file self-contained desktop UI (dark cyber theme)
src/proxhunter/
  config.py             Settings dataclass, URL normalization, CLI parser
  grabber.py            26 providers / 69 feeds, regex extraction, JSON parsers, rarity tracking
  checker.py            Phase-1 check, Phase-2 1MB DL/UL test, score calculation, async supervisor
  controller.py         Pause / resume / stop / skip state machine + dynamic worker targets
  writer.py             Async real-time writer (aiofiles)
  app.py, ui.py         Legacy rich CLI pipeline
tests/                  Standalone unit, local mock scenario, and real-run pipeline tests
run.bat                 Zero-setup launcher (creates .venv + launches GUI)
build.bat               Standalone Windows .exe builder (PyInstaller)
requirements.txt        Python dependencies
```

---

## Running Tests

Each test file is standalone (no `pytest` required). Run from the project root:

```bat
.venv\Scripts\python.exe tests\test_grabber.py
.venv\Scripts\python.exe tests\test_checker.py
.venv\Scripts\python.exe tests\test_writer.py
.venv\Scripts\python.exe tests\test_controller.py
.venv\Scripts\python.exe tests\test_export.py
.venv\Scripts\python.exe tests\test_quality.py
.venv\Scripts\python.exe tests\test_tarpit.py
.venv\Scripts\python.exe tests\test_phase2_mock.py
.venv\Scripts\python.exe tests\test_phase2_live.py
.venv\Scripts\python.exe tests\test_sequential_p2.py
```

Live end-to-end pipeline test (requires Internet):

```bat
.venv\Scripts\python.exe tests\test_real_run_pipeline.py
```

In-app WebView2 smoke self-test (backs up and restores `settings.json` automatically):

```bat
set NEXUS_SMOKE=1
.venv\Scripts\python.exe desktop.pyw
```

---

## Providers (26)

ProxyScrape · Geonode · Proxifly · Monosans · TheSpeedX · Clarketm · Jetkai · Hookzof · Roosterkid · HProxy · IPLocate · GFPCom · Maximilianfeix · Vakhov · Hideip.me · MMPX12 · Zevtyardt · ALIILAPRO · Vann-Dev · Anonym0usWork1221 · openproxylist.xyz · rdavydov · ShiftyTR · prxchk · spys.me · proxylist.download

*(Note: `spys.me` currently sits behind a Cloudflare challenge and may return 0 proxies without a browser.)*

---

## Requirements

- Windows 10/11 with Microsoft Edge WebView2 Runtime
- Python 3.10+ (tested with Python 3.13)
- Packages in `requirements.txt`: `aiohttp`, `aiohttp-socks`, `aiofiles`, `rich`, `pywebview`

---

## Disclaimer

Use this tool responsibly. Only test proxies and target endpoints that you are authorized to access, and respect the terms of service and rate limits of upstream providers and target sites.

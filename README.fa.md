<p align="center">
  <img src="gui/icon.png" width="96" alt="لوگوی ProxHunter">
</p>

<div dir="rtl">

# ProxHunter

**[English](README.md)** | **[نسخه فارسی](README.fa.md)**

اپلیکیشن دسکتاپ ویندوز مستقل (مبتنی بر `pywebview` و `asyncio`) که پروکسی‌های عمومی را از **۶۹ فید در ۲۶ ارائه‌دهنده** (یا فایل `.txt` محلی شما) جمع‌آوری می‌کند، آن‌ها را در دو مرحله اعتبارسنجی می‌کند، امتیاز می‌دهد و امکان کپی یا خروجی گرفتن آنی از بهترین پروکسی‌ها را فراهم می‌کند.

---

## ویژگی‌ها

- **جمع‌آورنده چندارائه‌دهنده** — ۲۶ ارائه‌دهنده و ۶۹ فید (پروتکل‌های HTTP، HTTPS، SOCKS4، SOCKS5، APIهای JSON و لیست‌های خام GitHub) همراه با انتخاب‌گر جمع‌شو، دکمه `ALL PROVIDERS`، سقف دریافت و گزینه `MAX (Unlimited)`.
- **حالت فایل محلی (`.txt`)** — انتخاب‌گر بومی ویندوز با پشتیبانی از فرمت‌های `ip:port`، `protocol://ip:port` و خطوط نامرتب (مسیر فایل ذخیره می‌شود و در `START` بعدی اعمال می‌گردد).
- **هدف بررسی دلخواه (Target URL)** — گزینه پیش‌فرض `Google (generate_204)` به‌همراه ورودی `Custom` (پیشوند `https://` به‌طور خودکار اضافه می‌شود). پاسخ‌های WAF (`403` / `429` / `503`) همیشه به‌عنوان Dead/Blocked محسوب می‌شوند، نه Live.
- **فاز ۱ — بررسی زنده‌بودن و سطح ناشناس‌بودن (`LIVE`)** — هم‌زمانی محدود با سقف زمان سخت‌گیرانه (`timeout + 1.0 s`) تا پروکسی‌های tarpit هیچ‌گاه صف را قفل نکنند، به‌همراه تشخیص ناشناس‌بودن (`ELITE` / `ANON` / `TRANS`).
- **فاز ۲ — تست واقعی انتقال داده (`STRONG` / `DATA_FAIL`)** — تست ترتیبی و اختیاری **۱ مگابایت دانلود + ۱ مگابایت آپلود** روی پروکسی‌های `LIVE` (اندپوینت اصلی Cloudflare و جایگزین CacheFly/httpbin). ردیف‌های `DATA_FAIL` با رنگ قرمز در پنل راست نمایش داده می‌شوند و هیچ‌گاه در `Copy All` یا `Export Strong` قرار نمی‌گیرند.
- **امتیاز کیفیت و کمیابی (Rarity)** — امتیاز ترکیبی `0–95` بر اساس سرعت، تأخیر، ناشناس‌بودن، پروتکل (`socks5` > `socks4` > `http`) و کمیابی (`sources_count`: تعداد فیدهایی که همان پروکسی را فهرست کرده‌اند). پنل طلایی بر اساس امتیاز مرتب می‌شود.
- **کنترل آنی و تغییر زنده تعداد تردها** — `PAUSE` / `RESUME` / `STOP` فوری (حتی حین دریافت فیدها)، دکمه طلایی `Start Data Test Now` برای رفتن سریع به فاز ۲، و **امکان کم یا زیاد کردن `Threads` و `Data Workers` در حالت `PAUSE`** (اعمال روی `RESUME`).
- **کنسول دوپنله و بدون هم‌پوشانی** — نمایش فشرده دولایه با پینگ کوچک سمت راست، کلیک برای کپی تکی، دکمه `Copy All` (فقط سالم‌ها)، فیلتر `Show Only Working` و خروجی‌های `Export All Live` و `Export Strong` (با یادآوری آخرین پوشه ذخیره‌سازی).
- **ذخیره‌سازی تنظیمات** — ذخیره اتمیک در `settings.json` و بازیابی خودکار در اجرای بعدی.

---

## شروع سریع

### اجرا از سورس (ویندوز)

</div>

```bat
run.bat
```

<div dir="rtl">

در اولین اجرا، `run.bat` به‌صورت خودکار محیط مجازی `.venv` را می‌سازد، وابستگی‌های `requirements.txt` را نصب می‌کند و برنامه را بدون پنجره سیاه کنسول باز می‌کند. پس از ساخت `.venv`، دابل‌کلیک روی `desktop.pyw` هم همین کار را انجام می‌دهد.

برای اجرا همراه با کنسول و دیدن لاگ خطاها:

</div>

```bat
.venv\Scripts\python.exe desktop.pyw
```

<div dir="rtl">

### ساخت فایل اجرایی (`.exe`)

</div>

```bat
build.bat
```

<div dir="rtl">

فایل `build.bat` در صورت نیاز `PyInstaller` را داخل `.venv` نصب می‌کند و خروجی تک‌فایل را در مسیر زیر می‌سازد:

</div>

```text
dist\ProxHunter.exe
```

<div dir="rtl">

هنگام اجرای فایل `.exe`، فایل `settings.json` و پوشه‌های `output\` و `data\` درست در کنار فایل اجرایی ذخیره می‌شوند.

---

## فایل‌های خروجی

| مسیر | توضیح |
|---|---|
| `output\live_http.txt` | پروکسی‌های `LIVE` / `STRONG` پروتکل HTTP (در هر `START` بازنویسی می‌شود). |
| `output\live_socks4.txt` | نتایج SOCKS4 با فرمت `socks4://IP:PORT`. |
| `output\live_socks5.txt` | نتایج SOCKS5 با فرمت `socks5://IP:PORT`. |
| `settings.json` | تنظیمات ذخیره‌شده رابط کاربری (در `.gitignore` قرار دارد). |
| `data\phase2_debug.log` | لاگ تلاش‌های انتقال داده فاز ۲ (چرخش در `512 KB`). |
| `data\p2_trace.log` | لاگ ردیابی پایپ‌لاین فاز ۲ (چرخش در `512 KB`). |

---

## ساختار پروژه

</div>

```text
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

<div dir="rtl">

---

## اجرای تست‌ها

هر فایل تست مستقل است (نیازی به `pytest` نیست). از ریشه پروژه اجرا کنید:

</div>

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

<div dir="rtl">

تست پایپ‌لاین واقعی (نیازمند اینترنت):

</div>

```bat
.venv\Scripts\python.exe tests\test_real_run_pipeline.py
```

<div dir="rtl">

تست خودکار رابط کاربری داخل WebView2 (فایل `settings.json` به‌صورت خودکار پشتیبان‌گیری و بازیابی می‌شود):

</div>

```bat
set NEXUS_SMOKE=1
.venv\Scripts\python.exe desktop.pyw
```

<div dir="rtl">

---

## ارائه‌دهندگان (۲۶ مورد)

ProxyScrape · Geonode · Proxifly · Monosans · TheSpeedX · Clarketm · Jetkai · Hookzof · Roosterkid · HProxy · IPLocate · GFPCom · Maximilianfeix · Vakhov · Hideip.me · MMPX12 · Zevtyardt · ALIILAPRO · Vann-Dev · Anonym0usWork1221 · openproxylist.xyz · rdavydov · ShiftyTR · prxchk · spys.me · proxylist.download

*(توضیح: `spys.me` در حال حاضر پشت چالش Cloudflare است و بدون مرورگر ممکن است ۰ پروکسی برگرداند.)*

---

## پیش‌نیازها

- ویندوز ۱۰ یا ۱۱ همراه با Microsoft Edge WebView2 Runtime
- پایتون 3.10 یا بالاتر (تست‌شده روی Python 3.13)
- بسته‌های داخل `requirements.txt`: `aiohttp`، `aiohttp-socks`، `aiofiles`، `rich` و `pywebview`

---

## سلب مسئولیت

از این ابزار به‌صورت مسئولانه استفاده کنید. فقط پروکسی‌ها و مقاصدی را بررسی کنید که مجاز به تست آن‌ها هستید و به قوانین و محدودیت‌های ارائه‌دهندگان و سایت‌های هدف احترام بگذارید.

</div>

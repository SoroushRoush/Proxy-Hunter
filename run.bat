@echo off
rem ============================================================
rem  proxhunter launcher (Windows) - launches the NEXUS GUI
rem    run.bat            -> GUI without a black console window
rem    Fully self-contained: creates .venv inside this folder on
rem    first run and installs every dependency into it.
rem
rem  NOTE: keep this file pure ASCII. Never add chcp to a batch
rem  file: it shifts cmd's parser byte offset and corrupts the
rem  script (produces infinite "'... ' is not recognized" loops).
rem ============================================================
setlocal EnableExtensions
title ProxHunter
cd /d "%~dp0"

rem ---------- 1) resolve python: prefer the project .venv ----------
set "PYEXE="
if exist ".venv\Scripts\python.exe" set PYEXE=".venv\Scripts\python.exe"

if not defined PYEXE (
    py -3 -c "import sys" >nul 2>nul && set "PYEXE=py -3"
)
if not defined PYEXE python -c "import sys" >nul 2>nul && set "PYEXE=python"
if not defined PYEXE python3 -c "import sys" >nul 2>nul && set "PYEXE=python3"
if not defined PYEXE if exist "%LocalAppData%\Programs\Python\Python313\python.exe" set PYEXE="%LocalAppData%\Programs\Python\Python313\python.exe"
if not defined PYEXE if exist "%LocalAppData%\Programs\Python\Python312\python.exe" set PYEXE="%LocalAppData%\Programs\Python\Python312\python.exe"
if not defined PYEXE if exist "%LocalAppData%\Programs\Python\Python311\python.exe" set PYEXE="%LocalAppData%\Programs\Python\Python311\python.exe"

if not defined PYEXE (
    echo.
    echo  [X] Python not found! Neither "py" nor "python" is on PATH.
    echo      Install Python from python.org with "Add to PATH" enabled.
    echo.
    pause
    exit /b 1
)

rem ---------- 2) create the project venv on first run ----------
if not exist ".venv\Scripts\python.exe" (
    echo  [i] first run: creating .venv inside this folder ...
    %PYEXE% -m venv .venv
    if errorlevel 1 (
        echo  [X] venv creation failed.
        pause
        exit /b 1
    )
    set PYEXE=".venv\Scripts\python.exe"
)

rem ---------- 3) deps: install into the venv only if missing ----------
%PYEXE% -c "import aiohttp, aiohttp_socks, aiofiles, rich, webview" >nul 2>nul
if errorlevel 1 (
    echo  [i] installing dependencies into .venv: aiohttp, aiohttp-socks, aiofiles, rich, pywebview ...
    %PYEXE% -m pip install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo  [X] pip install failed - check internet/proxy.
        echo      Manual command:  %PYEXE% -m pip install -r requirements.txt
        echo.
        pause
        exit /b 1
    )
)

rem ---------- 4) launch GUI with the venv pythonw (NO console window) ----------
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" desktop.pyw
) else (
    echo  [X] .venv pythonw missing - something deleted .venv. Delete .venv and rerun.
    pause
)
exit /b 0

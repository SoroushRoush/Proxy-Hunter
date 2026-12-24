@echo off
rem ============================================================
rem  ProxHunter - Windows EXE Builder
rem    build.bat -> builds dist\ProxHunter.exe
rem
rem  NOTE: keep this file pure ASCII. Never add chcp to a batch
rem  file: it shifts cmd's parser byte offset and corrupts it.
rem ============================================================
setlocal EnableExtensions
title Build ProxHunter EXE
cd /d "%~dp0"

rem ---------- 1) resolve python: prefer the project .venv ----------
set "PYEXE="
if exist ".venv\Scripts\python.exe" set PYEXE=".venv\Scripts\python.exe"

if not defined PYEXE (
    py -3 -c "import sys" >nul 2>nul && set "PYEXE=py -3"
)
if not defined PYEXE python -c "import sys" >nul 2>nul && set "PYEXE=python"
if not defined PYEXE python3 -c "import sys" >nul 2>nul && set "PYEXE=python3"

if not defined PYEXE (
    echo.
    echo  [X] Python not found! Install Python 3.10+ with "Add to PATH".
    echo.
    pause
    exit /b 1
)

rem ---------- 2) create .venv on first run if missing ----------
if not exist ".venv\Scripts\python.exe" (
    echo  [i] creating .venv ...
    %PYEXE% -m venv .venv
    if errorlevel 1 (
        echo  [X] venv creation failed.
        pause
        exit /b 1
    )
    set PYEXE=".venv\Scripts\python.exe"
)

rem ---------- 3) ensure runtime deps + pyinstaller ----------
%PYEXE% -c "import aiohttp, aiohttp_socks, aiofiles, rich, webview" >nul 2>nul
if errorlevel 1 (
    echo  [i] installing runtime dependencies ...
    %PYEXE% -m pip install -r requirements.txt
    if errorlevel 1 (
        echo  [X] runtime dependency install failed.
        pause
        exit /b 1
    )
)

%PYEXE% -c "import PyInstaller" >nul 2>nul
if errorlevel 1 (
    echo  [i] installing PyInstaller into .venv ...
    %PYEXE% -m pip install pyinstaller
    if errorlevel 1 (
        echo  [X] PyInstaller install failed.
        pause
        exit /b 1
    )
)

rem ---------- 4) clean old build artifacts ----------
if exist "build" rmdir /s /q "build"
if exist "dist" rmdir /s /q "dist"
if exist "ProxHunter.spec" del /q "ProxHunter.spec"

rem ---------- 5) build standalone single-file executable ----------
echo.
echo  [i] building dist\ProxHunter.exe ...
echo.
%PYEXE% -m PyInstaller ^
    --noconfirm ^
    --clean ^
    --onefile ^
    --noconsole ^
    --name "ProxHunter" ^
    --icon "%~dp0gui\icon.ico" ^
    --paths "src" ^
    --add-data "gui;gui" ^
    --collect-submodules webview ^
    --collect-submodules python_socks ^
    --collect-submodules aiohttp_socks ^
    --hidden-import aiofiles ^
    --hidden-import aiohttp ^
    --hidden-import rich ^
    desktop.pyw

if errorlevel 1 (
    echo.
    echo  [X] Build failed! Check the output above.
    echo.
    pause
    exit /b 1
)

rem ---------- 6) ensure output\ and data\ exist next to the exe ----------
if not exist "dist\output" mkdir "dist\output"
if not exist "dist\data" mkdir "dist\data"

rem ---------- 7) refresh Windows Explorer icon cache ----------
if exist "%SystemRoot%\System32\ie4uinit.exe" "%SystemRoot%\System32\ie4uinit.exe" -show

echo.
echo  [+] Done! Executable created at:
echo      %~dp0dist\ProxHunter.exe
echo.
echo  Note: keep dist\ProxHunter.exe writable in its folder so
echo        settings.json, output\, and data\ are saved right next to it.
echo.
pause
exit /b 0

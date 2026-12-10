@echo off
setlocal EnableExtensions
title XAUUSD L2 bot - DASHBOARD
cd /d "%~dp0"

set "CONFIG=config.gold-perp.toml"
set "PORT=8790"

rem ------------------------------------------------------------------ python ---
set "PY="
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY (
    where python >nul 2>&1 && set "PY=python"
)
if not defined PY (
    where py >nul 2>&1 && set "PY=py -3.12"
)
if not defined PY (
    echo [ERROR] Python not found on PATH.
    echo         Install Python 3.12, then run: pip install -r requirements.txt
    pause
    exit /b 1
)
if not exist "%CONFIG%" (
    echo [ERROR] %CONFIG% not found in %CD%
    pause
    exit /b 1
)

rem ------------------------------------------------------------- execution mode ---
set "LIVEMODE="
findstr /r /c:"^mode[ ]*=[ ]*\"live\"" "%CONFIG%" >nul 2>&1 && set "LIVEMODE=1"

echo.
if defined LIVEMODE (
    echo ==============================================================
    echo   XAUUSD L2 bot   DASHBOARD - the config says mode = "live"
    echo   The Start button in the browser will send REAL MT5 orders.
    echo   config: %CONFIG%
    echo ==============================================================
) else (
    echo ==============================================================
    echo   XAUUSD L2 bot   DASHBOARD - paper mode
    echo   config: %CONFIG%
    echo ==============================================================
)
echo.
echo   Lot size for every order:
echo     type a number   - trade that fixed size, for example 0.01
echo     press ENTER     - size each trade from risk_per_trade_pct
echo.
set "LOTS="
set /p "LOTS=  Lots [auto]: "
set "LOTS=%LOTS: =%"
set "LOTARG="
if not "%LOTS%"=="" (
    set "BAD="
    for /f "delims=0123456789." %%a in ("%LOTS%") do set "BAD=1"
    if defined BAD (
        echo.
        echo [ERROR] "%LOTS%" is not a lot size - digits and a dot only, for example 0.01
        pause
        exit /b 1
    )
    set "LOTARG=--lots %LOTS%"
)

if defined LIVEMODE (
    echo.
    set "CONFIRM="
    set /p "CONFIRM=  Type LIVE to start a live dashboard: "
    if /i not "%CONFIRM%"=="LIVE" (
        echo.
        echo   aborted - nothing was started
        pause
        exit /b 1
    )
)

echo.
netstat -an 2>nul | findstr "LISTENING" | findstr /r /c:":%PORT% " >nul 2>&1
if %errorlevel%==0 (
    echo.
    echo   Dashboard already running on port %PORT% - opening it in your browser.
    start "" "http://127.0.0.1:%PORT%/"
    pause
    exit /b 0
)

echo   dashboard: http://127.0.0.1:%PORT%
echo   the engine starts with the page - use Start/Stop in the UI
echo   Ctrl+C here to stop the server
echo.
start "" "http://127.0.0.1:%PORT%/"
%PY% -m bot serve -c "%CONFIG%" --host 127.0.0.1 --port %PORT% %LOTARG%
set "CODE=%ERRORLEVEL%"
echo.
echo   server exited with code %CODE%
pause

@echo off
setlocal EnableExtensions
title XAUUSD L2 bot - LIVE
cd /d "%~dp0"

set "CONFIG=config.gold-perp.toml"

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

echo.
echo ==============================================================
echo   XAUUSD Level 2 bot   LIVE - REAL MONEY
echo   MetaTrader 5 must be running, logged in, algo trading ON
echo   config: %CONFIG%
echo ==============================================================
echo.
echo   preflight: symbol, contract spec, spread, tick age
echo.
%PY% -m bot doctor -c "%CONFIG%"
echo.
echo   If the symbol, spread or tick age above look wrong, press Ctrl+C,
echo   fix the [mapping] block in %CONFIG%, and run this again.
echo.
pause

rem ----------------------------------------------------------------- lot size ---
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

rem ------------------------------------------------------------- final confirm ---
echo.
set "CONFIRM="
set /p "CONFIRM=  Type LIVE to send real orders: "
if /i not "%CONFIRM%"=="LIVE" (
    echo.
    echo   aborted - nothing was sent
    pause
    exit /b 1
)

echo.
echo   starting LIVE - Ctrl+C to stop
echo.
%PY% -m bot run -c "%CONFIG%" --live %LOTARG%
set "CODE=%ERRORLEVEL%"
echo.
echo   bot exited with code %CODE%
pause

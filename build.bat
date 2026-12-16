@echo off
setlocal EnableDelayedExpansion

echo ============================================================
echo  ATR-TASKBAR - Build Script
echo ============================================================
echo.

set PYTHON=
for %%C in (python py python3) do (
    if not defined PYTHON (
        %%C --version >nul 2>&1
        if not errorlevel 1 set PYTHON=%%C
    )
)
if not defined PYTHON (
    echo ERROR: Python not found.
    echo Install from https://www.python.org/downloads/ and check "Add to PATH".
    pause & exit /b 1
)
echo  Using: %PYTHON%
echo.

echo [1/4] Installing runtime dependencies...
%PYTHON% -m pip install -r requirements.txt
if errorlevel 1 ( echo ERROR: pip install failed. & pause & exit /b 1 )

echo.
echo [2/4] Installing PyInstaller...
%PYTHON% -m pip install -U "pyinstaller>=6.6"
if errorlevel 1 ( echo ERROR: PyInstaller install failed. & pause & exit /b 1 )

echo.
echo [3/4] Pre-generating UIAutomation bindings for comtypes...
%PYTHON% -c "import comtypes.client; comtypes.client.GetModule('UIAutomationCore.dll'); print('  UIAutomationClient bindings OK')"
if errorlevel 1 (
    echo WARNING: Could not pre-generate UIAutomation bindings.
    echo          The .exe may fail to measure taskbar content width.
)

echo.
echo [4/4] Building ATR-TASKBAR.exe ...
%PYTHON% -m PyInstaller --onefile --noconsole --noconfirm --clean ^
    --optimize 1 ^
    --exclude-module tkinter --exclude-module unittest --exclude-module pydoc ^
    --exclude-module doctest --exclude-module test ^
    --name ATR-TASKBAR ^
    --icon=logo\logo.ico ^
    --add-data "logo\logo.png;logo" ^
    --hidden-import pystray._win32 ^
    --collect-all comtypes ^
    --collect-all winrt ^
    ATR-TASKBAR.py

echo.
if exist dist\ATR-TASKBAR.exe (
    echo ============================================================
    echo  SUCCESS  -  dist\ATR-TASKBAR.exe is ready
    echo ============================================================
    echo.
    echo  1. Exit ATR-TASKBAR from the tray: right-click its icon then Exit
    echo  2. Run dist\ATR-TASKBAR.exe
) else (
    echo ============================================================
    echo  BUILD FAILED  -  check the output above for errors
    echo ============================================================
)
pause

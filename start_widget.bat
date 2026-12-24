@echo off
setlocal
set "PYTHONUTF8=1"
if defined BILLION_CONTEXT_PYTHON (
    start "" "%BILLION_CONTEXT_PYTHON%" "%~dp0launch_widget.pyw" --singleton
    exit /b 0
)
pythonw -c "import sys" >nul 2>nul
if not errorlevel 1 (
    start "" pythonw "%~dp0launch_widget.pyw" --singleton
    exit /b 0
)
pyw -3 -c "import sys" >nul 2>nul
if not errorlevel 1 (
    start "" pyw -3 "%~dp0launch_widget.pyw" --singleton
    exit /b 0
)
for /f "delims=" %%D in ('dir /b /ad /o-n "%LOCALAPPDATA%\Programs\Python\Python*" 2^>nul') do (
    if exist "%LOCALAPPDATA%\Programs\Python\%%D\pythonw.exe" (
        start "" "%LOCALAPPDATA%\Programs\Python\%%D\pythonw.exe" "%~dp0launch_widget.pyw" --singleton
        exit /b 0
    )
)
echo [billion-context] Python 3 (pythonw.exe) not found. Install Python 3 or set BILLION_CONTEXT_PYTHON. 1>&2
exit /b 1

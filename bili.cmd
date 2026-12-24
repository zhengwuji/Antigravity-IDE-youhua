@echo off
setlocal
set "PYTHONUTF8=1"
if defined BILLION_CONTEXT_PYTHON (
    "%BILLION_CONTEXT_PYTHON%" "%~dp0bili.py" %*
    exit /b %ERRORLEVEL%
)
python -c "import sys; sys.exit(0 if sys.version_info[0]>=3 else 2)" >nul 2>nul
if not errorlevel 1 (
    python "%~dp0bili.py" %*
    exit /b %ERRORLEVEL%
)
py -3 -c "import sys; sys.exit(0 if sys.version_info[0]>=3 else 2)" >nul 2>nul
if not errorlevel 1 (
    py -3 "%~dp0bili.py" %*
    exit /b %ERRORLEVEL%
)
for /f "delims=" %%D in ('dir /b /ad /o-n "%LOCALAPPDATA%\Programs\Python\Python*" 2^>nul') do (
    if exist "%LOCALAPPDATA%\Programs\Python\%%D\python.exe" (
        "%LOCALAPPDATA%\Programs\Python\%%D\python.exe" "%~dp0bili.py" %*
        exit /b %ERRORLEVEL%
    )
)
echo [billion-context] Python 3 not found. Install Python 3 or set BILLION_CONTEXT_PYTHON. 1>&2
exit /b 1

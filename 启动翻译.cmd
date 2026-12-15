@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "LGT_PYTHON="
call :probe "%~dp0.venv\Scripts"
call :probe "%~dp0venv\Scripts"
if defined CONDA_PREFIX call :probe "%CONDA_PREFIX%"
call :probe "%USERPROFILE%\miniconda3"
call :probe "%USERPROFILE%\anaconda3"
if not defined LGT_PYTHON for /f "delims=" %%I in ('where.exe pythonw.exe 2^>nul') do call :probe "%%~dpI."
if not defined LGT_PYTHON (
    echo Python 3.10+ and the translator dependencies are required.
    echo Run: python -m pip install -r requirements.txt
    if /i not "%~1"=="--check" pause
    popd
    exit /b 1
)
if /i "%~1"=="--check" (
    echo Ready: "%LGT_PYTHON%"
) else (
    start "" "%LGT_PYTHON%" -B "%~dp0main.py" --desktop
)
popd
exit /b 0

:probe
if defined LGT_PYTHON exit /b
if not exist "%~1\pythonw.exe" exit /b
if not exist "%~1\python.exe" exit /b
"%~1\python.exe" -B -c "import sys,importlib.util as u;sys.exit(0 if sys.version_info >= (3,10) and all(u.find_spec(m) for m in ('fastapi','uvicorn','requests','webview','multipart','aiohttp')) else 1)" >nul 2>&1
if not errorlevel 1 set "LGT_PYTHON=%~1\pythonw.exe"
exit /b

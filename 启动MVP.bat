@echo off
setlocal EnableExtensions
cd /d "%~dp0"
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONPATH=%CD%"
set "PORT=%~1"
if "%PORT%"=="" set "PORT=8765"
set "VENV_PY=%CD%\.venv\Scripts\python.exe"

if not exist "%VENV_PY%" (
  echo [1/3] Creating Python virtual environment .venv ...
  where py >nul 2>nul
  if %errorlevel%==0 (
    py -3 -m venv .venv
  ) else (
    python -m venv .venv
  )
  if not exist "%VENV_PY%" (
    echo Failed to create virtual environment. Please install Python 3.11+ first.
    pause
    exit /b 1
  )
)

"%VENV_PY%" -c "import sqlalchemy, docx, pptx, reportlab, PIL" >nul 2>nul
if not %errorlevel%==0 (
  echo [2/3] Installing Python dependencies ...
  "%VENV_PY%" -m pip install --upgrade pip
  "%VENV_PY%" -m pip install -r requirements\base.txt
  if not %errorlevel%==0 (
    echo Dependency installation failed. Check network and retry.
    pause
    exit /b 1
  )
)

echo [3/3] Starting server on http://127.0.0.1:%PORT% ...
"%VENV_PY%" -m app.cli serve --port %PORT% --open
if not %errorlevel%==0 pause

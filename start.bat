@echo off
cd /d "%~dp0"
setlocal
set "STAMP="
if exist .venv\.installed set /p STAMP=<.venv\.installed
if not "%STAMP%"=="%CD%" (
  py -3 -m venv --clear .venv || goto :fail
  .venv\Scripts\python -m pip install -q -e . || goto :fail
  .venv\Scripts\python -m playwright install chromium || goto :fail
  cd > .venv\.installed
)
.venv\Scripts\selkie
exit /b
:fail
echo Install Python 3.11 or newer from https://python.org first.
pause

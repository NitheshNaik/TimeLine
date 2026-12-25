@echo off
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo Setting up for the first time. This takes a few minutes.
  python -m venv .venv && .venv\Scripts\python -m pip install -r requirements.txt || (pause & exit /b 1)
)
.venv\Scripts\python -m timeline_video.webui
pause

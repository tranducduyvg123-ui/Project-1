@echo off
rem Chay ban phat trien tu ma nguon (can Python va ffmpeg). Dung build.bat de tao ung dung .exe.
cd /d %~dp0
where ffmpeg >nul 2>nul
if errorlevel 1 (
  echo Chua cai ffmpeg. Mo PowerShell va chay: winget install Gyan.FFmpeg
  pause
  exit /b 1
)
if not exist .venv py -3 -m venv .venv
call .venv\Scripts\activate
pip install -r requirements.txt -q
python desktop.py

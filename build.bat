@echo off
cd /d %~dp0
echo === Build Video Dub Tool ===
if not exist .venv-build py -3 -m venv .venv-build
call .venv-build\Scripts\activate
pip install -r requirements.txt -r requirements-build.txt || goto :err
powershell -ExecutionPolicy Bypass -File scripts\fetch_ffmpeg.ps1 || goto :err
powershell -ExecutionPolicy Bypass -File scripts\fetch_webview2.ps1 || goto :err
pyinstaller VideoDubTool.spec --noconfirm || goto :err
echo.
echo Xong ban chay thu: dist\VideoDubTool\VideoDubTool.exe
where iscc >nul 2>nul
if errorlevel 1 (
  echo Chua co Inno Setup nen chua tao Setup.exe. Cai Inno Setup 6 roi chay lai de tao.
) else (
  iscc installer\VideoDubTool.iss || goto :err
  echo Bo cai dat: installer\Output
)
pause
exit /b 0
:err
echo.
echo Build that bai. Xem thong bao loi ben tren.
pause
exit /b 1

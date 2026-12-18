# Tải bộ cài WebView2 của Microsoft để trình cài đặt dùng khi máy chưa có.
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force build | Out-Null
if (Test-Path build\MicrosoftEdgeWebview2Setup.exe) { exit 0 }
Invoke-WebRequest 'https://go.microsoft.com/fwlink/p/?LinkId=2124703' -OutFile build\MicrosoftEdgeWebview2Setup.exe

# Tải ffmpeg.exe và ffprobe.exe vào build\bin để đóng gói cùng ứng dụng.
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force build\bin | Out-Null
if ((Test-Path build\bin\ffmpeg.exe) -and (Test-Path build\bin\ffprobe.exe)) { Write-Host 'ffmpeg da co'; exit 0 }
$zip = 'build\ffmpeg.zip'
Invoke-WebRequest 'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip' -OutFile $zip
Expand-Archive $zip build\ffmpeg_tmp -Force
Get-ChildItem build\ffmpeg_tmp -Recurse -Include ffmpeg.exe, ffprobe.exe | Copy-Item -Destination build\bin -Force
Remove-Item build\ffmpeg_tmp, $zip -Recurse -Force
if (-not (Test-Path build\bin\ffmpeg.exe)) { throw 'Khong tim thay ffmpeg.exe sau khi giai nen' }

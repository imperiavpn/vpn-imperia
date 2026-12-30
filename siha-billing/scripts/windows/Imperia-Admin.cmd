@echo off
setlocal
set "launcher=%LOCALAPPDATA%\VPN-Imperia\Imperia-Admin.ps1"
if not exist "%launcher%" (
  echo Imperia Admin launcher missing: "%launcher%"
  pause
  exit /b 1
)
if /I "%~1"=="--check" (
  "%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -STA -File "%launcher%" -Check
  exit /b
)
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -STA -File "%launcher%"

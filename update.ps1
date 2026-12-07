# Gets the newest code from GitHub and restarts the agent. Your keys (.env) are kept.
# Run in PowerShell as Administrator:  powershell -ExecutionPolicy Bypass -File D:\DSR-Quotes-Agent\update.ps1
$ErrorActionPreference = "Stop"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Here
Write-Host "Downloading the newest version..." -ForegroundColor Cyan
git pull
Stop-ScheduledTask -TaskName "DSR Quotes Agent" -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Where-Object { $_.CommandLine -like "*agent.py*" } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
& "$Here\install.ps1"

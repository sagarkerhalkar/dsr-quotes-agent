# Gets the newest code from GitHub and restarts the agent. Your keys (.env) are kept.
# Run in PowerShell as Administrator:  powershell -ExecutionPolicy Bypass -File D:\DSR-Quotes-Agent\update.ps1
$ErrorActionPreference = "Stop"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Here
Write-Host "Downloading the newest version..." -ForegroundColor Cyan
# Windows sometimes drops hidden desktop.ini files inside the .git folder, which breaks git ("bad object refs/desktop.ini")
Get-ChildItem "$Here\.git" -Recurse -Force -Filter desktop.ini -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
git pull
if ($LASTEXITCODE -ne 0) {
    Write-Host "Download FAILED - the agent was NOT updated. Send this screen to Claude." -ForegroundColor Red
    exit 1
}
Write-Host ("Now on version: " + (git log -1 --format="%h %cd" --date=format:"%d %b %H:%M")) -ForegroundColor Green
Stop-ScheduledTask -TaskName "DSR Quotes Agent" -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Where-Object { $_.CommandLine -like "*agent.py*" } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Get-ScheduledTask -TaskName "DSR Quotes Agent - *" -ErrorAction SilentlyContinue | Stop-ScheduledTask -ErrorAction SilentlyContinue
& "$Here\install.ps1"
# every extra page (pages\<name>\.env) restarts with the new code too
Get-ChildItem "$Here\pages" -Directory -ErrorAction SilentlyContinue | Where-Object { Test-Path "$($_.FullName)\.env" } |
  ForEach-Object { & "$Here\install.ps1" -Page $_.Name }

# DSR Quotes Agent - Windows installer
# Makes the agent start automatically when the computer turns on (even before anyone logs in)
# and restart by itself if it ever stops.
#
# Run ONCE, in PowerShell opened "as Administrator", inside this folder:
#   powershell -ExecutionPolicy Bypass -File .\install.ps1
# A second Instagram page (its keys in pages\<name>\.env):
#   powershell -ExecutionPolicy Bypass -File .\install.ps1 -Page inspires
param([string]$Page = "")

$ErrorActionPreference = "Stop"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Here
$TaskName = "DSR Quotes Agent"
$PageArg = ""; $Log = "agent.log"; $Runner = "run_agent.bat"
if ($Page) {
    $TaskName = "DSR Quotes Agent - $Page"; $PageArg = " --page $Page"
    $Log = "pages\$Page\agent.log"; $Runner = "run_agent_$Page.bat"
    if (-not (Test-Path "$Here\pages\$Page\.env")) { Write-Host "Missing pages\$Page\.env" -ForegroundColor Red; exit 1 }
}

function Say($t, $c = "Cyan") { Write-Host $t -ForegroundColor $c }

# 0. Must be Administrator
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
          [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { Say "Please open PowerShell with 'Run as administrator' and try again." Red; exit 1 }

# 1. Python
Say "1/5  Checking Python..."
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py -or $py -like "*WindowsApps*") {
    Say "     Installing Python for all users (needs internet)..."
    winget install -e --id Python.Python.3.12 --scope machine --silent --accept-package-agreements --accept-source-agreements
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
    $py = (Get-Command python -ErrorAction SilentlyContinue).Source
}
if (-not $py -or $py -like "*WindowsApps*") {
    Say "Python not found. Install it from python.org (tick 'Add python.exe to PATH' and 'Install for all users'), then run this again." Red
    exit 1
}
Say "     Using $py" Green

# 2. Packages
Say "2/5  Installing packages..."
& $py -m pip install --quiet --upgrade pip
& $py -m pip install --quiet -r "$Here\requirements.txt"

# 3. Keys
Say "3/5  Checking your keys (.env)..."
if (-not (Test-Path "$Here\.env")) {
    Copy-Item "$Here\.env.example" "$Here\.env"
    Say "     Notepad will open. Paste each key after its = sign, press Ctrl+S, then CLOSE Notepad." Yellow
    Start-Process notepad "$Here\.env" -Wait
}
$envText = (Get-Content "$Here\.env" -Raw) + "`n" + $(if ($Page) { Get-Content "$Here\pages\$Page\.env" -Raw } else { "" })
foreach ($k in "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "IG_USER_ID", "IG_ACCESS_TOKEN") {
    if ($envText -notmatch "(?m)^$k=\S+") { Say "     Missing: $k  (open .env in Notepad and fill it, then run this again)" Red; exit 1 }
}
Say "     Keys look filled in." Green

# 4. Runner script (keeps the agent alive, writes a log)
Say "4/5  Creating the background task..."
$runner = @"
@echo off
cd /d "$Here"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
:loop
echo ---- start %date% %time% ---- >> $Log
"$py" -u agent.py$PageArg >> $Log 2>&1
echo ---- stopped %date% %time%, restarting in 15s ---- >> $Log
ping -n 16 127.0.0.1 >nul
goto loop
"@
Set-Content -Path "$Here\$Runner" -Value $runner -Encoding ASCII

# 5. Scheduled task: at startup, as SYSTEM (no login needed), restart on failure, no time limit
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
$action    = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$Here\$Runner`"" -WorkingDirectory $Here
$trigger   = New-ScheduledTaskTrigger -AtStartup
$trigger.Delay = "PT1M"   # wait 1 minute after boot so the internet is ready
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
             -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) `
             -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings | Out-Null

# Never sleep while plugged in (so 8:30 AM samples always arrive)
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0

Say "5/5  Starting it now..."
Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 8
Say ""
Say "DONE! The agent is running in the background and will start by itself after every restart." Green
Say "Test it: open http://localhost:2115 in Chrome, then send /help to your Telegram bot."
Say "See what it's doing:  Get-Content `"$Here\agent.log`" -Tail 20"

# Stops the DSR Quotes Agent and removes the auto-start task.
# Run in PowerShell as Administrator:  powershell -ExecutionPolicy Bypass -File .\uninstall.ps1
$TaskName = "DSR Quotes Agent"
Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Where-Object { $_.CommandLine -like "*agent.py*" } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Write-Host "DSR Quotes Agent stopped and removed from startup." -ForegroundColor Green

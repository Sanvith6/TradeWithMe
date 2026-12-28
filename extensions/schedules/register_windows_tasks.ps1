# Registers SkopaqTrader extensions pre-market (08:30 IST) and post-market (16:00 IST)
# jobs in Windows Task Scheduler using .venv\Scripts\python.exe.
# Run in PowerShell from the repository root.

$ErrorActionPreference = "Stop"

$RepoRoot = (Get-Location).Path
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $PythonExe)) {
    throw "Python venv executable not found at $PythonExe"
}

$PremarketAction = New-ScheduledTaskAction `
    -Execute $PythonExe `
    -Argument "extensions\scheduler.py --job premarket --symbols RELIANCE,TCS,INFY,HDFCBANK,ICICIBANK" `
    -WorkingDirectory $RepoRoot

$PremarketTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At 8:30AM

Register-ScheduledTask `
    -TaskName "Skopaq-Premarket" `
    -Action $PremarketAction `
    -Trigger $PremarketTrigger `
    -Description "SkopaqTrader pre-market verify_all + catalyst crawl + daily brief (IST)" `
    -Force

$PostmarketAction = New-ScheduledTaskAction `
    -Execute $PythonExe `
    -Argument "extensions\scheduler.py --job postmarket" `
    -WorkingDirectory $RepoRoot

$PostmarketTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At 4:00PM

Register-ScheduledTask `
    -TaskName "Skopaq-Postmarket" `
    -Action $PostmarketAction `
    -Trigger $PostmarketTrigger `
    -Description "SkopaqTrader post-market EOD reconciliation + reflection scorecard (IST)" `
    -Force

Write-Host "Registered Skopaq-Premarket (08:30) and Skopaq-Postmarket (16:00) Mon-Fri tasks."

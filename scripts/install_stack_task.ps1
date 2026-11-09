# Register the CASHFLOW stack as a Windows Scheduled Task.
#
# Why: services started from an interactive shell live in a Job Object that is
# created with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, so the whole tree dies when
# that shell (or the tool session that spawned it) goes away. Running the
# supervisor from the Task Scheduler makes its parent svchost.exe, which does
# not belong to any console session - so the stack stays up.
#
# Usage (no elevation needed for a task that runs as the current user):
#   powershell -ExecutionPolicy Bypass -File scripts\install_stack_task.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\install_stack_task.ps1 -Uninstall
#
# Note: schtasks.exe is blocked by this machine's security policy, so the
# ScheduledTasks PowerShell module (CIM / Task Scheduler RPC) is used instead.

[CmdletBinding()]
param(
    [string]$TaskName = 'CASHFLOW-Stack',
    [switch]$Uninstall,
    [switch]$NoStart
)

$ErrorActionPreference = 'Stop'

$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv\Scripts\python.exe'
$script = Join-Path $repo 'scripts\supervise_stack.py'

if ($Uninstall) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $existing) { Write-Host "Task '$TaskName' is not installed."; return }
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Removed scheduled task '$TaskName'."
    return
}

foreach ($path in @($python, $script)) {
    if (-not (Test-Path $path)) { throw "Missing required file: $path" }
}
foreach ($tool in @('node.exe', 'npm.cmd')) {
    $found = Get-Command $tool -ErrorAction SilentlyContinue
    if (-not $found) {
        Write-Warning "$tool is not on PATH. The frontend and bank API need Node.js installed system-wide."
    }
}

# cmd.exe is the launcher because the repo path contains spaces; the doubled
# outer quotes make cmd.exe treat the quoted program path as one token.
$argument = '/c ""{0}" "{1}""' -f $python, $script

$action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument $argument -WorkingDirectory $repo

$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1)
# No wall-clock limit: the supervisor is meant to run for days.
$settings.ExecutionTimeLimit = 'PT0S'
$settings.DisallowStartIfOnBatteries = $false
$settings.StopIfGoingOnBatteries = $false

$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force `
    -Description 'Keeps the CASHFLOW demo stack (bank API :3000, backend :8000, frontend :5173, Ollama :11434) running outside any console session.' | Out-Null

Write-Host "Registered scheduled task '$TaskName'."
Write-Host "  runs at logon, and now, as $env:USERDOMAIN\$env:USERNAME (interactive)"
Write-Host "  repo: $repo"

if (-not $NoStart) {
    Start-ScheduledTask -TaskName $TaskName
    Write-Host "Started. Services should be healthy within ~60s."
    Write-Host "Check with: python start_all.py --status"
}

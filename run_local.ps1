# Runs the GA6 chart agent on this laptop: checks the exam status once a minute and solves the chart when it opens.
# Settings come from .env (made by setup_local.py). Stop: end the "TDS GA6 chart" scheduled task.
Set-Location $PSScriptRoot
if (-not (Test-Path .env)) { Write-Host "Run setup_local.py first"; exit 1 }
foreach ($line in Get-Content .env) {
    if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$') { [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2].Trim(), 'Process') }
}
$env:GIT_AUTHOR_NAME = 'tds-ga6-agent'; $env:GIT_AUTHOR_EMAIL = 'tds-ga6-agent@users.noreply.github.com'
$env:GIT_COMMITTER_NAME = 'tds-ga6-agent'; $env:GIT_COMMITTER_EMAIL = 'tds-ga6-agent@users.noreply.github.com'
$env:PYTHONIOENCODING = 'utf-8'
Add-Type -Namespace Tds -Name Power -MemberDefinition '[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint flags);'
while ($true) {
    [void][Tds.Power]::SetThreadExecutionState([uint32]2147483649)  # keep the laptop awake while this runs
    & "$PSScriptRoot\.venv\Scripts\python.exe" night_chart.py --watch 60 *>> "$PSScriptRoot\run.log"
    Start-Sleep -Seconds 5
}

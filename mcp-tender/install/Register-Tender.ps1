[CmdletBinding()]
param (
    [string] $Pythonw = "$env:LOCALAPPDATA\boring-mcp-tender\venv\Scripts\pythonw.exe",
    [string] $Config = "$env:LOCALAPPDATA\boring-mcp-tender\tender.json"
)

$ErrorActionPreference = 'Stop'
$Pythonw = (Get-Item -LiteralPath $Pythonw).FullName
$Config = (Get-Item -LiteralPath $Config).FullName
$Log = Join-Path (Split-Path -Parent $Config) 'tender.log'
$User = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$Action = New-ScheduledTaskAction -Execute $Pythonw -Argument ('-m boring_mcp_tender.agent run --config "{0}" --log-file "{1}"' -f $Config, $Log)
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
$Principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
$Settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

Register-ScheduledTask -TaskName 'Boring MCP Tender' -Action $Action -Trigger $Trigger -Principal $Principal -Settings $Settings

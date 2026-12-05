<#
.SYNOPSIS
One-command installer for Gemini Dispatch on Windows (Antigravity plugin + Tailscale worker).
#>
[CmdletBinding()]
param(
    [int]$Port = 8765,
    [string]$Token = "",
    [string]$DiscordWebhook = "",
    [string]$PluginDir = "$env:USERPROFILE\.gemini\config\plugins\gemini-dispatch",
    [switch]$PluginOnly,
    [switch]$WorkerOnly,
    [switch]$NoService,
    [switch]$AllowSkipPermissions,
    [switch]$Uninstall,
    [switch]$Help
)

$ErrorActionPreference = "Stop"

if ($Help) {
    Write-Host @"
Gemini Dispatch Windows Installer

Usage:
  .\install.ps1 [options]

Options:
  -Port <port>              Worker listen port (default: 8765)
  -Token <secret>           Optional Bearer token for worker /tasks endpoints
  -DiscordWebhook <url>     Save Discord webhook URL to ~\.gemini-dispatch\discord_webhook.txt
  -PluginDir <path>         Plugin install path (default: ~\.gemini\config\plugins\gemini-dispatch)
  -PluginOnly               Only install the Antigravity plugin (do not start worker)
  -WorkerOnly               Only install/start the worker daemon
  -NoService                Start hidden background process instead of creating a Scheduled Task
  -AllowSkipPermissions     Allow callers to pass --dangerously-skip-permissions
  -Uninstall                Stop worker task/process and remove installed plugin
  -Help                     Show this help
"@
    exit 0
}

$SrcDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$StateDir = "$env:USERPROFILE\.gemini-dispatch"
$TaskName = "GeminiDispatchWorker"

function Find-Python {
    foreach ($cmd in @("python", "python3", "py")) {
        $found = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($found) {
            $args = if ($cmd -eq "py") { @("-3", "-c", "import sys; print(sys.executable); raise SystemExit(0 if sys.version_info >= (3, 10) else 1)") } else { @("-c", "import sys; print(sys.executable); raise SystemExit(0 if sys.version_info >= (3, 10) else 1)") }
            try {
                $exe = & $found.Source @args 2>$null
                if ($LASTEXITCODE -eq 0 -and $exe) {
                    return ($exe | Select-Object -Last 1).Trim()
                }
            } catch {}
        }
    }
    throw "Python 3.10+ is required and was not found on PATH."
}

function Find-Agy {
    $candidates = @()
    $cmd = Get-Command "agy" -ErrorAction SilentlyContinue
    if ($cmd) { $candidates += $cmd.Source }
    $candidates += @(
        "$env:USERPROFILE\.local\bin\agy.exe",
        "$env:USERPROFILE\.local\bin\agy.cmd",
        "$env:LOCALAPPDATA\Programs\Antigravity\agy.exe"
    )
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c)) { return $c }
    }
    return $null
}

function Stop-Worker {
    $existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existingTask) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    }
    Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like "*worker_server.py*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

if ($Uninstall) {
    Write-Host "Stopping Gemini Dispatch worker..."
    Stop-Worker
    if (Test-Path $PluginDir) {
        Remove-Item -Recurse -Force $PluginDir
        Write-Host "Removed $PluginDir"
    }
    Write-Host "Uninstalled. (State in $StateDir was preserved.)"
    exit 0
}

$PythonBin = Find-Python
$AgyBin = Find-Agy

New-Item -ItemType Directory -Force -Path $StateDir | Out-Null

if ($DiscordWebhook) {
    Set-Content -Path "$StateDir\discord_webhook.txt" -Value $DiscordWebhook.Trim() -Encoding UTF8
    Write-Host "Saved Discord webhook to $StateDir\discord_webhook.txt"
}

if (-not $WorkerOnly) {
    Write-Host "Installing plugin to $PluginDir..."
    New-Item -ItemType Directory -Force -Path $PluginDir | Out-Null
    foreach ($item in @("plugin.json", "nodes.example.json", "README.md", "coordinator", "worker", "skills", "rules", "scripts", "tests")) {
        $src = Join-Path $SrcDir $item
        $dst = Join-Path $PluginDir $item
        if (Test-Path $src) {
            if (Test-Path $dst) { Remove-Item -Recurse -Force $dst }
            Copy-Item -Recurse -Force $src $dst
        }
    }

    $McpCfg = @{
        mcpServers = @{
            "gemini-dispatch" = @{
                command = $PythonBin
                args = @((Join-Path $PluginDir "coordinator\mcp_server.py"))
                env = @{ GEMINI_DISPATCH_PORT = "$Port" }
            }
        }
    } | ConvertTo-Json -Depth 5
    Set-Content -Path (Join-Path $PluginDir "mcp_config.json") -Value $McpCfg -Encoding UTF8
    Write-Host "Updated $PluginDir\mcp_config.json"
}

if (-not $PluginOnly) {
    $WorkerScript = Join-Path $PluginDir "worker\worker_server.py"
    if (-not (Test-Path $WorkerScript)) {
        $WorkerScript = Join-Path $SrcDir "worker\worker_server.py"
    }

    Stop-Worker

    $WorkerArgs = @("`"$WorkerScript`"", "--port", "$Port")
    if ($AgyBin) { $WorkerArgs += @("--agy-bin", "`"$AgyBin`"") }
    if ($Token) { $WorkerArgs += @("--token", "`"$Token`"") }
    if ($AllowSkipPermissions) { $WorkerArgs += "--allow-skip-permissions" }
    $ArgString = $WorkerArgs -join " "

    if (-not $NoService) {
        try {
            $Action = New-ScheduledTaskAction -Execute $PythonBin -Argument $ArgString
            $Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
            $Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
            Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Description "Gemini Dispatch Tailscale Worker" -Force | Out-Null
            Start-ScheduledTask -TaskName $TaskName
            Write-Host "Started Scheduled Task: $TaskName"
        } catch {
            Write-Warning "Could not register Scheduled Task ($_); falling back to background process."
            Start-Process -FilePath $PythonBin -ArgumentList $ArgString -WindowStyle Hidden -RedirectStandardOutput "$StateDir\worker.log" -RedirectStandardError "$StateDir\worker.err.log"
        }
    } else {
        Start-Process -FilePath $PythonBin -ArgumentList $ArgString -WindowStyle Hidden -RedirectStandardOutput "$StateDir\worker.log" -RedirectStandardError "$StateDir\worker.err.log"
        Write-Host "Started worker in background (log: $StateDir\worker.log)"
    }

    Start-Sleep -Seconds 2
    $TsIp = $null
    if (Get-Command "tailscale" -ErrorAction SilentlyContinue) {
        $TsIp = (& tailscale ip -4 2>$null | Select-Object -First 1)
        if ($TsIp) { $TsIp = $TsIp.Trim() }
    }
    $HealthHost = if ($TsIp) { $TsIp } else { "127.0.0.1" }
    Write-Host "Checking http://${HealthHost}:${Port}/health..."
    try {
        $resp = Invoke-RestMethod -Uri "http://${HealthHost}:${Port}/health" -TimeoutSec 5
        Write-Host ($resp | ConvertTo-Json -Compress)
    } catch {
        Write-Warning "Health check did not respond yet: $_"
    }
}

if ($AgyBin) {
    Write-Host ""
    & $AgyBin plugin list 2>$null | Select-String -Pattern "gemini-dispatch" -Context 0,2
} else {
    Write-Host ""
    Write-Host "Note: 'agy' CLI was not found on PATH. Install Antigravity CLI and log in before dispatching tasks to this node."
}

Write-Host "Done! Restart your Antigravity session to load the gemini-dispatch MCP tools."

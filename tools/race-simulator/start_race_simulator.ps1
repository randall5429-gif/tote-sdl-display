param(
    [switch]$KeepData,
    [switch]$NoWindows,
    # Let other devices on the network open the control panel and TVs.
    # The panel has no login, so this is opt-in.
    [switch]$Network
)

$ErrorActionPreference = "Stop"

$ToolRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = (Resolve-Path (Join-Path $ToolRoot "..\..")).Path
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$Simulator = Join-Path $ToolRoot "race_simulator.py"
$RuntimeData = Join-Path $ToolRoot "runtime-data"
$HttpPort = 18020
$SdlPort = 17012
$RecomPort = 11246
$PanelPort = 18021
$BaseUrl = "http://127.0.0.1:$HttpPort"

if (-not (Test-Path -LiteralPath $Python)) {
    throw "Python environment not found. Run the main Tote Display Start.bat once first."
}

function Test-Healthz {
    try {
        $Response = Invoke-WebRequest -Uri "$BaseUrl/healthz" -UseBasicParsing -TimeoutSec 1
        return $Response.StatusCode -eq 200
    } catch {
        return $false
    }
}

function Stop-ProcessTree {
    param([int]$ProcessId)
    # A venv python.exe is a launcher that starts a second python.exe doing
    # the work; stopping only the launcher leaves that child running.
    & taskkill.exe /PID $ProcessId /T /F 2>&1 | Out-Null
}

function Clear-SimulatorPorts {
    # A simulator window closed with its X button can leave this project's
    # display server or panel running and holding the simulator's ports.
    $Venv = Join-Path $ProjectRoot ".venv"
    $Owners = @(Get-NetTCPConnection -State Listen -LocalPort $HttpPort, $PanelPort, $SdlPort -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess)
    $Owners += @(Get-NetUDPEndpoint -LocalPort $RecomPort -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess)
    foreach ($Owner in ($Owners | Sort-Object -Unique)) {
        $Process = Get-CimInstance Win32_Process -Filter "ProcessId=$Owner" -ErrorAction SilentlyContinue
        if (-not $Process) { continue }
        $CommandLine = [string]$Process.CommandLine
        $OurSimulator = $CommandLine.IndexOf($Venv, [StringComparison]::OrdinalIgnoreCase) -ge 0 -and
            ($CommandLine -match '(^|\s|")app\.py' -or $CommandLine -match 'race_simulator\.py')
        if (-not $OurSimulator) {
            throw "A simulator port is in use by $($Process.Name) (process $Owner). Close it and start again."
        }
        $Root = $Owner
        $Parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($Process.ParentProcessId)" -ErrorAction SilentlyContinue
        if ($Parent -and [string]$Parent.CommandLine -eq $CommandLine) { $Root = $Parent.ProcessId }
        Write-Host "Stopping a simulator process left over from an earlier session ($Root)..." -ForegroundColor Yellow
        Stop-ProcessTree $Root
    }
    Start-Sleep -Milliseconds 500
}

Clear-SimulatorPorts
if (Test-Healthz) {
    throw "Port $HttpPort is still serving a display. Close the other race simulator window first."
}

New-Item -ItemType Directory -Path $RuntimeData -Force | Out-Null
if (-not $KeepData) {
    # The server replays today's REcom captures on start. Clearing them gives
    # every simulator session a clean meeting instead of the last session's
    # races and results.
    $Captures = Join-Path $RuntimeData "captures"
    if (Test-Path -LiteralPath $Captures) {
        Get-ChildItem -LiteralPath $Captures -File -Filter "*.jsonl" | Remove-Item -Force
    }
    $History = Join-Path $RuntimeData "recom-result-history.json"
    if (Test-Path -LiteralPath $History) { Remove-Item -LiteralPath $History -Force }
}

$BindHost = if ($Network) { "0.0.0.0" } else { "127.0.0.1" }

$env:TOTE_DATA_DIR = $RuntimeData
$env:TOTE_HTTP_HOST = $BindHost
$env:TOTE_HTTP_PORT = "$HttpPort"
$env:TOTE_TCP_HOST = "127.0.0.1"
$env:TOTE_TCP_PORT = "$SdlPort"
$env:TOTE_SDL_MODE = "listen"
$env:TOTE_RECOM_UDP_HOST = "127.0.0.1"
$env:TOTE_RECOM_UDP_PORT = "$RecomPort"
$env:TOTE_RECOM_ALLOWED_IP = "127.0.0.1"

$Server = $null
try {
    Write-Host "Starting isolated display server on $BaseUrl ..." -ForegroundColor Cyan
    # -NoNewWindow keeps the server in this console, so closing the simulator
    # window also closes the server (a hidden window would outlive it).
    $Server = Start-Process -FilePath $Python `
        -ArgumentList @("app.py") `
        -WorkingDirectory $ProjectRoot `
        -NoNewWindow `
        -RedirectStandardOutput (Join-Path $RuntimeData "server-output.log") `
        -RedirectStandardError (Join-Path $RuntimeData "server-error.log") `
        -PassThru

    $Ready = $false
    for ($Attempt = 0; $Attempt -lt 60; $Attempt++) {
        if ($Server.HasExited) { break }
        if (Test-Healthz) { $Ready = $true; break }
        Start-Sleep -Milliseconds 250
    }
    if (-not $Ready) {
        throw "The display server did not start. Check tools\race-simulator\runtime-data\server-error.log."
    }

    Write-Host "Display server ready. Live production ports are not used." -ForegroundColor Green
    if ($Network) {
        $Addresses = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
            Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" } |
            Select-Object -ExpandProperty IPAddress)
        foreach ($Address in $Addresses) {
            Write-Host "From other devices: control panel http://${Address}:$PanelPort/  TVs http://${Address}:$HttpPort/display/tv1" -ForegroundColor Green
        }
        $Public = @(Get-NetConnectionProfile -ErrorAction SilentlyContinue | Where-Object NetworkCategory -eq "Public")
        if ($Public) {
            Write-Host "This network is set to Public: allow Python through Windows Firewall (tick Public) when asked, or set the network to Private." -ForegroundColor Yellow
        }
    }
    $Arguments = @($Simulator, "--recom-port", "$RecomPort", "--sdl-port", "$SdlPort", "--display-url", $BaseUrl, "--panel-port", "$PanelPort", "--panel-host", $BindHost)
    if (-not $NoWindows) { $Arguments += "--open-windows" }
    & $Python @Arguments
} finally {
    if ($Server) {
        Stop-ProcessTree $Server.Id
    }
}

param(
    [string]$BaseUrl = "http://192.0.2.73:8010",
    [switch]$DryRun,
    [switch]$SingleMonitorTest,
    [string]$MonitorFixturePath = "",
    [string]$StatusPath = "",
    [int]$WaitSeconds = 60
)

$ErrorActionPreference = "Stop"
$BaseUrl = $BaseUrl.TrimEnd("/")
$ClientRoot = Join-Path $env:LOCALAPPDATA "RSTC\ToteDisplayClient"
$ProfileRoot = Join-Path $ClientRoot "edge-profiles"
if (-not $StatusPath) { $StatusPath = Join-Path $ClientRoot "vgs-display-client-status.json" }

function Write-ClientStatus {
    param([hashtable]$Value)
    $directory = Split-Path -Parent $StatusPath
    if (-not (Test-Path -LiteralPath $directory)) {
        New-Item -ItemType Directory -Force -Path $directory | Out-Null
    }
    $temporary = "$StatusPath.tmp"
    [IO.File]::WriteAllText($temporary, ($Value | ConvertTo-Json -Depth 8), (New-Object Text.UTF8Encoding($false)))
    Move-Item -LiteralPath $temporary -Destination $StatusPath -Force
}

function Get-DisplayNumber {
    param([string]$DeviceName)
    $match = [regex]::Match($DeviceName, "DISPLAY(\d+)$", "IgnoreCase")
    if ($match.Success) { return [int]$match.Groups[1].Value }
    return 999
}

function Get-ConnectedDisplays {
    $items = @()
    if ($MonitorFixturePath) {
        $fixture = Get-Content -LiteralPath $MonitorFixturePath -Raw | ConvertFrom-Json
        foreach ($item in @($fixture)) {
            $items += [pscustomobject]@{
                display_number = Get-DisplayNumber ([string]$item.device_name)
                device_name = [string]$item.device_name
                primary = [bool]$item.primary
                bounds = [ordered]@{ x=[int]$item.x; y=[int]$item.y; width=[int]$item.width; height=[int]$item.height }
            }
        }
    } else {
        Add-Type -AssemblyName System.Windows.Forms
        foreach ($screen in [System.Windows.Forms.Screen]::AllScreens) {
            $items += [pscustomobject]@{
                display_number = Get-DisplayNumber $screen.DeviceName
                device_name = $screen.DeviceName
                primary = $screen.Primary
                bounds = [ordered]@{
                    x=$screen.Bounds.X; y=$screen.Bounds.Y
                    width=$screen.Bounds.Width; height=$screen.Bounds.Height
                }
            }
        }
    }
    return @($items | Sort-Object display_number)
}

function Find-Edge {
    $candidates = New-Object System.Collections.Generic.List[string]
    Get-Command "msedge.exe" -All -ErrorAction SilentlyContinue |
        Where-Object { $_.Source } |
        ForEach-Object { $candidates.Add($_.Source) }
    foreach ($candidate in @(
        (Join-Path $env:ProgramFiles "Microsoft\Edge\Application\msedge.exe"),
        (Join-Path ${env:ProgramFiles(x86)} "Microsoft\Edge\Application\msedge.exe"),
        (Join-Path $env:LocalAppData "Microsoft\Edge\Application\msedge.exe")
    )) {
        if ($candidate) { $candidates.Add($candidate) }
    }
    return $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
}

function Wait-ForToteServer {
    $deadline = [DateTime]::UtcNow.AddSeconds([Math]::Max(1, $WaitSeconds))
    while ([DateTime]::UtcNow -lt $deadline) {
        try {
            $response = Invoke-WebRequest -UseBasicParsing -Uri "$BaseUrl/healthz" -TimeoutSec 2
            if ($response.StatusCode -eq 200) { return $true }
        } catch {
            Start-Sleep -Milliseconds 500
        }
    }
    return $false
}

function Stop-ManagedEdge {
    if (-not (Test-Path -LiteralPath $ProfileRoot)) { return }
    Get-CimInstance Win32_Process -Filter "Name='msedge.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($ProfileRoot, [StringComparison]::OrdinalIgnoreCase) -ge 0 } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

$status = [ordered]@{
    version = 1
    checked_at = [DateTime]::Now.ToString("o")
    healthy = $false
    dry_run = [bool]$DryRun
    single_monitor_test = [bool]$SingleMonitorTest
    base_url = $BaseUrl
    browser_path = $null
    displays = @()
    mappings = @()
    warnings = @()
    error = $null
}

try {
    $serverUri = $null
    if (-not [Uri]::TryCreate($BaseUrl, [UriKind]::Absolute, [ref]$serverUri) -or $serverUri.Scheme -notin @("http", "https")) {
        throw "BaseUrl must be a complete HTTP address, for example http://192.0.2.73:8010."
    }

    $displays = @(Get-ConnectedDisplays)
    $edge = Find-Edge
    $status.browser_path = $edge
    $status.displays = @($displays)
    if (-not $DryRun) {
        Write-Host "Windows reports $($displays.Count) active display(s):" -ForegroundColor Cyan
        foreach ($item in $displays) {
            $primaryLabel = if ($item.primary) { " primary" } else { "" }
            Write-Host "  $($item.device_name)$primaryLabel at $($item.bounds.x),$($item.bounds.y) ($($item.bounds.width)x$($item.bounds.height))"
        }
    }

    # Production leaves Display 1 to VGS. Test mode tiles all three channels
    # on the primary screen as ordinary app windows that are easy to close.
    $targets = if ($SingleMonitorTest) {
        @(
            [ordered]@{ channel_number=1; display_number=1; role="TV Channel 1"; path="/display/tv1"; profile="tv1"; mode="app"; slot=1 },
            [ordered]@{ channel_number=2; display_number=1; role="TV Channel 2"; path="/display/tv2"; profile="tv2"; mode="app"; slot=2 },
            [ordered]@{ channel_number=3; display_number=1; role="TV Channel 3"; path="/display/tv3"; profile="tv3"; mode="app"; slot=3 }
        )
    } else {
        @(
            [ordered]@{ channel_number=1; display_number=2; role="TV Channel 1"; path="/display/tv1"; profile="tv1"; mode="kiosk"; slot=0 },
            [ordered]@{ channel_number=2; display_number=3; role="TV Channel 2"; path="/display/tv2"; profile="tv2"; mode="kiosk"; slot=0 },
            [ordered]@{ channel_number=3; display_number=4; role="TV Channel 3"; path="/display/tv3"; profile="tv3"; mode="kiosk"; slot=0 }
        )
    }

    $availableOutputs = @($displays | Where-Object { -not $_.primary } | Sort-Object display_number)
    $mappings = @()
    foreach ($target in $targets) {
        $display = if ($SingleMonitorTest) {
            $displays | Sort-Object @{Expression="primary";Descending=$true}, display_number | Select-Object -First 1
        } else {
            $outputIndex = $target.channel_number - 1
            if ($outputIndex -lt $availableOutputs.Count) { $availableOutputs[$outputIndex] } else { $null }
        }
        $bounds = if ($display -and $SingleMonitorTest) {
            $leftWidth = [Math]::Floor($display.bounds.width / 2)
            $rightWidth = $display.bounds.width - $leftWidth
            $topHeight = [Math]::Floor($display.bounds.height / 2)
            $bottomHeight = $display.bounds.height - $topHeight
            if ($target.slot -eq 1) {
                [ordered]@{ x=$display.bounds.x; y=$display.bounds.y; width=$leftWidth; height=$topHeight }
            } elseif ($target.slot -eq 2) {
                [ordered]@{ x=($display.bounds.x + $leftWidth); y=$display.bounds.y; width=$rightWidth; height=$topHeight }
            } else {
                [ordered]@{ x=($display.bounds.x + [Math]::Floor($display.bounds.width / 4)); y=($display.bounds.y + $topHeight); width=$leftWidth; height=$bottomHeight }
            }
        } elseif ($display) {
            $display.bounds
        } else {
            $null
        }
        $mapping = [ordered]@{
            channel_number = $target.channel_number
            display_number = $target.display_number
            actual_display_number = if ($display) { $display.display_number } else { $null }
            role = $target.role
            url = "$BaseUrl$($target.path)"
            profile = $target.profile
            mode = $target.mode
            connected = [bool]$display
            device_name = if ($display) { $display.device_name } else { $null }
            bounds = $bounds
            window_started = $false
            process_id = $null
        }
        if (-not $display) {
            $status.warnings += "No active non-primary monitor is available for $($target.role) (normally Windows Display $($target.display_number)); it was not opened."
        }
        $mappings += $mapping
    }
    $status.mappings = $mappings

    if (-not $edge) { throw "Microsoft Edge was not found on this VGS PC." }

    if ($DryRun) {
        $status.healthy = ($mappings | Where-Object { -not $_.connected }).Count -eq 0
        Write-ClientStatus $status
        $status | ConvertTo-Json -Depth 8
        exit 0
    }

    Write-Host "Waiting for Tote server at $BaseUrl ..." -ForegroundColor Cyan
    if (-not (Wait-ForToteServer)) {
        throw "Cannot reach $BaseUrl/healthz. Check the test PC address, Tote server, network, and Windows Firewall port 8010."
    }

    New-Item -ItemType Directory -Force -Path $ProfileRoot | Out-Null
    Stop-ManagedEdge
    Start-Sleep -Milliseconds 500

    foreach ($mapping in $mappings) {
        if (-not $mapping.connected) { continue }
        $profile = Join-Path $ProfileRoot $mapping.profile
        New-Item -ItemType Directory -Force -Path $profile | Out-Null
        $bounds = $mapping.bounds
        $arguments = @(
            "--user-data-dir=`"$profile`"",
            "--no-first-run",
            "--disable-session-crashed-bubble",
            "--window-position=$($bounds.x),$($bounds.y)",
            "--window-size=$($bounds.width),$($bounds.height)"
        )
        if ($mapping.mode -eq "kiosk") {
            $arguments += @("--kiosk", "--edge-kiosk-type=fullscreen", $mapping.url)
        } else {
            $arguments += "--app=$($mapping.url)"
        }
        $process = Start-Process -FilePath $edge -ArgumentList $arguments -PassThru
        $mapping.window_started = $true
        $mapping.process_id = $process.Id
        $location = if ($SingleMonitorTest) { "the single-monitor test layout" } else { "$($mapping.device_name) (output $($mapping.channel_number))" }
        Write-Host "$($mapping.role) opened on $location." -ForegroundColor Green
    }

    foreach ($warning in $status.warnings) { Write-Host $warning -ForegroundColor Yellow }
    $startedCount = @($mappings | Where-Object { $_.window_started }).Count
    if ($startedCount -eq 0) {
        throw "No channel windows were opened. Windows Displays 2-4 are not visible in this session. For a one-monitor or Remote Desktop check, run 'tools\vgs-tests\Test VGS Displays on One Monitor.bat'."
    }
    $status.healthy = ($mappings | Where-Object { -not $_.connected }).Count -eq 0
    Write-ClientStatus $status
} catch {
    $status.error = $_.Exception.Message
    $status.healthy = $false
    Write-ClientStatus $status
    Write-Host "VGS DISPLAY START FAILED" -ForegroundColor Red
    Write-Host $status.error -ForegroundColor Red
    exit 1
}

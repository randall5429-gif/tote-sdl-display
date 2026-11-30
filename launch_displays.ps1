param(
    [string]$BaseUrl = "http://127.0.0.1:8010",
    [switch]$DryRun,
    [string]$MonitorFixturePath = "",
    [string]$StatusPath = "",
    [int]$WaitSeconds = 60
)

$ErrorActionPreference = "Stop"
$ProjectRoot = $PSScriptRoot
. (Join-Path $ProjectRoot "display_layout.ps1")
$DataRoot = Join-Path $ProjectRoot "data"
$ProfileRoot = Join-Path $DataRoot "edge-profiles"
if (-not $StatusPath) { $StatusPath = Join-Path $DataRoot "display-launcher-status.json" }

function Write-LauncherStatus {
    param([hashtable]$Value)
    $directory = Split-Path -Parent $StatusPath
    if (-not (Test-Path -LiteralPath $directory)) {
        New-Item -ItemType Directory -Force -Path $directory | Out-Null
    }
    $temporary = "$StatusPath.tmp"
    $json = $Value | ConvertTo-Json -Depth 8
    [IO.File]::WriteAllText($temporary, $json, (New-Object Text.UTF8Encoding($false)))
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
                bounds = [ordered]@{
                    x = [int]$item.x
                    y = [int]$item.y
                    width = [int]$item.width
                    height = [int]$item.height
                }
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
                    x = $screen.Bounds.X
                    y = $screen.Bounds.Y
                    width = $screen.Bounds.Width
                    height = $screen.Bounds.Height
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

function Wait-ForServer {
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
    base_url = $BaseUrl
    browser_path = $null
    displays = @()
    mappings = @()
    warnings = @()
    error = $null
}

try {
    $displays = @(Get-ConnectedDisplays)
    $edge = Find-Edge
    $status.browser_path = $edge
    $status.displays = @($displays)

    # Primary monitor: operator panel. Other monitors, in Windows display
    # number order: the public screens TV7-TV9 (GDI 1-3 as the console sends
    # it, mixes included).
    $roles = Get-DisplayRoles $displays
    $targets = @([ordered]@{ role="Operator panel"; path="/panel"; profile="panel"; mode="maximized"; display=$roles.panel })
    for ($index = 0; $index -lt $TvChannels.Count; $index++) {
        $channel = $TvChannels[$index]
        $targets += [ordered]@{
            role = "$($channel.ToUpper()) public (GDI $($index + 1))"
            path = "/display/$channel"
            profile = $channel
            mode = "kiosk"
            display = if ($index -lt $roles.tvs.Count) { $roles.tvs[$index] } else { $null }
        }
    }

    $mappings = @()
    foreach ($target in $targets) {
        $display = $target.display
        $mapping = [ordered]@{
            display_number = if ($display) { $display.display_number } else { $null }
            role = $target.role
            profile = $target.profile
            url = "$BaseUrl$($target.path)"
            mode = $target.mode
            connected = [bool]$display
            device_name = if ($display) { $display.device_name } else { $null }
            bounds = if ($display) { $display.bounds } else { $null }
            window_started = $false
            process_id = $null
        }
        if (-not $display) {
            $status.warnings += "No monitor is connected for $($target.role); it remains available at $($mapping.url)."
        }
        $mappings += $mapping
    }
    $status.mappings = $mappings

    if (-not $edge) {
        throw "Microsoft Edge was not found. The Tote server remains available, but display windows could not be opened."
    }

    if ($DryRun) {
        $status.healthy = ($mappings | Where-Object { -not $_.connected }).Count -eq 0
        Write-LauncherStatus $status
        $status | ConvertTo-Json -Depth 8
        exit 0
    }

    if (-not (Wait-ForServer)) {
        throw "The Tote server did not become ready at $BaseUrl within $WaitSeconds seconds."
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
            $arguments += @("--app=$($mapping.url)", "--start-maximized")
        }
        $process = Start-Process -FilePath $edge -ArgumentList $arguments -PassThru
        $mapping.window_started = $true
        $mapping.process_id = $process.Id
    }
    $status.healthy = ($mappings | Where-Object { -not $_.connected }).Count -eq 0
    Write-LauncherStatus $status
} catch {
    $status.error = $_.Exception.Message
    $status.healthy = $false
    Write-LauncherStatus $status
    if ($DryRun) {
        $status | ConvertTo-Json -Depth 8
        exit 1
    }
}

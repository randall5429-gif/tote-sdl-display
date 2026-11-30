param(
    [Parameter(Mandatory=$true)]
    [ValidateSet("tv1", "tv2", "tv3", "tv4", "tv5", "tv6", "tv7", "tv8", "tv9")]
    [string]$ChannelId,
    [Parameter(Mandatory=$true)]
    [ValidateSet("tv7", "tv8", "tv9")]
    [string]$TargetTv,
    [string]$BaseUrl = "http://127.0.0.1:8010"
)

$ErrorActionPreference = "Stop"
$ProjectRoot = $PSScriptRoot
. (Join-Path $ProjectRoot "display_layout.ps1")
$ProfileRoot = Join-Path $ProjectRoot "data\edge-profiles"

function Get-DisplayNumber {
    param([string]$DeviceName)
    $match = [regex]::Match($DeviceName, "DISPLAY(\d+)$", "IgnoreCase")
    if ($match.Success) { return [int]$match.Groups[1].Value }
    return 999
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

Add-Type -AssemblyName System.Windows.Forms
$displays = @([System.Windows.Forms.Screen]::AllScreens | ForEach-Object {
    [pscustomobject]@{
        display_number = Get-DisplayNumber $_.DeviceName
        device_name = $_.DeviceName
        primary = $_.Primary
        bounds = [ordered]@{ x = $_.Bounds.X; y = $_.Bounds.Y; width = $_.Bounds.Width; height = $_.Bounds.Height }
    }
})
$roles = Get-DisplayRoles $displays
$tvIndex = [array]::IndexOf($TvChannels, $TargetTv)
if ($tvIndex -ge $roles.tvs.Count) {
    throw "TV output $($TargetTv.ToUpper()) has no monitor: $($roles.tvs.Count) TV monitor(s) connected besides the operator panel."
}
$screen = $roles.tvs[$tvIndex]
$displayNumber = $screen.display_number

$edge = Find-Edge
if (-not $edge) { throw "Microsoft Edge was not found." }

$profile = Join-Path $ProfileRoot $TargetTv
New-Item -ItemType Directory -Force -Path $profile | Out-Null
Get-CimInstance Win32_Process -Filter "Name='msedge.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($profile, [StringComparison]::OrdinalIgnoreCase) -ge 0 } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Milliseconds 350

$bounds = $screen.bounds
$url = "$($BaseUrl.TrimEnd('/'))/display/$ChannelId"
$arguments = @(
    "--user-data-dir=`"$profile`"",
    "--no-first-run",
    "--disable-session-crashed-bubble",
    "--window-position=$($bounds.x),$($bounds.y)",
    "--window-size=$($bounds.width),$($bounds.height)",
    "--kiosk",
    "--edge-kiosk-type=fullscreen",
    $url
)
$process = Start-Process -FilePath $edge -ArgumentList $arguments -PassThru
[ordered]@{
    channel_id = $ChannelId
    target_tv = $TargetTv
    display_number = $displayNumber
    device_name = $screen.device_name
    url = $url
    process_id = $process.Id
} | ConvertTo-Json -Compress

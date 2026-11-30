[CmdletBinding()]
param(
    [ValidateRange(1, 65535)]
    [int]$ListenPort = 1236,
    [string]$VgsHost = "192.0.2.74",
    [ValidateRange(1, 65535)]
    [int]$VgsPort = 1235,
    [string]$TestPcHost = "127.0.0.1",
    [ValidateRange(1, 65535)]
    [int]$TestPcPort = 1237,
    [ValidateRange(30, 86400)]
    [int]$DurationSeconds = 600,
    [string]$OutputDirectory = "",
    [switch]$ConfirmRelayTest
)

$ErrorActionPreference = "Stop"
$scriptDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
if ([string]::IsNullOrWhiteSpace($OutputDirectory)) {
    $OutputDirectory = Join-Path $scriptDirectory "data\recom-udp-relay-probe"
}

Write-Host ""
Write-Host "=====================================" -ForegroundColor Cyan
Write-Host " RECOM UDP FAN-OUT RELAY" -ForegroundColor Cyan
Write-Host "=====================================" -ForegroundColor Cyan
Write-Host "Run this on: VGS PC"
Write-Host "REcom input: UDP 0.0.0.0:$ListenPort"
Write-Host "Old VGS:     UDP ${VgsHost}:$VgsPort"
Write-Host "New display: UDP ${TestPcHost}:$TestPcPort"
Write-Host "Maximum run: $DurationSeconds seconds"
Write-Host ""
Write-Host "Keep the old VGS OPEN on UDP port $VgsPort." -ForegroundColor Yellow
Write-Host "REcomDC must use the prepared UDP port-$ListenPort configuration." -ForegroundColor Yellow
Write-Host "Start this relay before restarting REcomDC." -ForegroundColor Yellow
Write-Host "Every datagram is captured and then forwarded unchanged." -ForegroundColor Yellow

if (-not $ConfirmRelayTest) {
    Write-Host ""
    $confirmation = Read-Host "Type UDP RELAY TEST to open the relay"
    if ($confirmation -cne "UDP RELAY TEST") {
        Write-Host "Relay cancelled. No UDP listener was opened." -ForegroundColor Yellow
        exit 2
    }
}

New-Item -ItemType Directory -Path $OutputDirectory -Force | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$capturePrefix = Join-Path $OutputDirectory "recom-udp-relay-$stamp"
$binaryPath = $capturePrefix + ".bin"
$tracePath = $capturePrefix + ".txt"

$udp = $null
$forwardUdp = $null
$capture = $null
$writer = $null
$trace = $null
$datagramCount = 0
$totalBytes = [long]0
$startedAt = [DateTime]::UtcNow
$deadline = $startedAt.AddSeconds($DurationSeconds)
$nextProgress = $startedAt.AddSeconds(30)
$vgsEndpoint = [Net.IPEndPoint]::new([Net.IPAddress]::Parse($VgsHost), $VgsPort)
$testPcEndpoint = [Net.IPEndPoint]::new([Net.IPAddress]::Parse($TestPcHost), $TestPcPort)

function Format-HexPreview {
    param([byte[]]$Bytes, [int]$Maximum = 96)

    $count = [Math]::Min($Bytes.Length, $Maximum)
    $hex = [Text.StringBuilder]::new()
    $ascii = [Text.StringBuilder]::new()
    for ($index = 0; $index -lt $count; $index++) {
        if ($index -gt 0) { [void]$hex.Append(" ") }
        [void]$hex.Append($Bytes[$index].ToString("X2"))
        $value = $Bytes[$index]
        if ($value -ge 32 -and $value -le 126) {
            [void]$ascii.Append([char]$value)
        } else {
            [void]$ascii.Append(".")
        }
    }

    [pscustomobject]@{
        Hex = $hex.ToString()
        Ascii = $ascii.ToString()
        Truncated = ($Bytes.Length -gt $count)
    }
}

function Disable-UdpConnectionReset {
    param([Net.Sockets.Socket]$Socket)

    # Windows turns an ICMP "port unreachable" response into WSAECONNRESET on
    # a later UDP operation. A display listener may briefly rebind its socket;
    # that must not take down the REcom receive side of this relay.
    try {
        $sioUdpConnectionReset = [int]-1744830452 # 0x9800000C
        [void]$Socket.IOControl(
            $sioUdpConnectionReset,
            [byte[]](0, 0, 0, 0),
            [byte[]]::new(0)
        )
    } catch {
        Write-Host "Warning: could not disable Windows UDP connection-reset reporting: $($_.Exception.Message)" -ForegroundColor Yellow
    }
}

try {
    $vgsListeners = @(Get-NetUDPEndpoint -LocalPort $VgsPort -ErrorAction SilentlyContinue)
    if ($vgsListeners.Count -eq 0) {
        Write-Host "WARNING: no local UDP listener currently owns port $VgsPort." -ForegroundColor Yellow
        Write-Host "Keep old VGS open; the relay will continue in case VGS rebinds the port." -ForegroundColor Yellow
    } else {
        $listenerDescriptions = foreach ($listener in $vgsListeners) {
            $ownerName = "PID $($listener.OwningProcess)"
            try {
                $owner = Get-Process -Id $listener.OwningProcess -ErrorAction Stop
                $ownerName = "$($owner.ProcessName) (PID $($listener.OwningProcess))"
            } catch { }
            "$($listener.LocalAddress):$($listener.LocalPort) owned by $ownerName"
        }
        Write-Host "Verified old-VGS UDP listener: $($listenerDescriptions -join '; ')" -ForegroundColor Green
    }

    $udp = [Net.Sockets.UdpClient]::new([Net.Sockets.AddressFamily]::InterNetwork)
    $udp.ExclusiveAddressUse = $true
    $udp.Client.SetSocketOption(
        [Net.Sockets.SocketOptionLevel]::Socket,
        [Net.Sockets.SocketOptionName]::ReuseAddress,
        $false
    )
    $udp.Client.ReceiveTimeout = 1000
    $udp.Client.Bind([Net.IPEndPoint]::new([Net.IPAddress]::Any, $ListenPort))
    Disable-UdpConnectionReset -Socket $udp.Client

    $forwardUdp = [Net.Sockets.UdpClient]::new([Net.Sockets.AddressFamily]::InterNetwork)
    Disable-UdpConnectionReset -Socket $forwardUdp.Client

    $capture = [IO.File]::Open($binaryPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::Read)
    $writer = [IO.BinaryWriter]::new($capture)
    $trace = [IO.StreamWriter]::new($tracePath, $false, [Text.UTF8Encoding]::new($false))
    $trace.AutoFlush = $true

    Write-Host ""
    Write-Host "UDP RELAY READY" -ForegroundColor Green
    Write-Host "Waiting for REcom datagrams and forwarding to old VGS plus the new display..."
    $trace.WriteLine("REcom UDP fan-out started: 0.0.0.0:$ListenPort -> ${VgsHost}:$VgsPort + ${TestPcHost}:$TestPcPort")

    while ([DateTime]::UtcNow -lt $deadline) {
        $remote = [Net.IPEndPoint]::new([Net.IPAddress]::Any, 0)
        try {
            $bytes = $udp.Receive([ref]$remote)
        } catch [Net.Sockets.SocketException] {
            if ($_.Exception.SocketErrorCode -eq [Net.Sockets.SocketError]::TimedOut) {
                if ([DateTime]::UtcNow -ge $nextProgress) {
                    $remaining = [Math]::Max(0, [Math]::Ceiling(($deadline - [DateTime]::UtcNow).TotalSeconds))
                    Write-Host "Still relaying ($remaining seconds remaining; $datagramCount datagrams forwarded)..."
                    $nextProgress = [DateTime]::UtcNow.AddSeconds(30)
                }
                continue
            }
            throw
        }

        $receivedAt = [DateTime]::UtcNow
        $sent = $forwardUdp.Send($bytes, $bytes.Length, $vgsEndpoint)
        if ($sent -ne $bytes.Length) {
            throw "Forwarded $sent of $($bytes.Length) bytes to old VGS."
        }
        $testSent = $forwardUdp.Send($bytes, $bytes.Length, $testPcEndpoint)
        if ($testSent -ne $bytes.Length) {
            throw "Forwarded $testSent of $($bytes.Length) bytes to the new display."
        }

        $datagramCount++
        $totalBytes += $bytes.Length
        $writer.Write($receivedAt.Ticks)
        $writer.Write([int]$bytes.Length)
        $writer.Write($bytes)
        $writer.Flush()

        $preview = Format-HexPreview -Bytes $bytes
        $line = "[{0:yyyy-MM-dd HH:mm:ss.fff}] datagram={1} source={2} bytes={3} forwarded={4}:{5}+{6}:{7}" -f `
            $receivedAt.ToLocalTime(), $datagramCount, $remote, $bytes.Length, $VgsHost, $VgsPort, $TestPcHost, $TestPcPort
        $trace.WriteLine($line)
        $trace.WriteLine("HEX   " + $preview.Hex + $(if ($preview.Truncated) { " ..." } else { "" }))
        $trace.WriteLine("ASCII " + $preview.Ascii + $(if ($preview.Truncated) { " ..." } else { "" }))
        $trace.WriteLine("")

        Write-Host ("Forwarded UDP datagram {0}: {1} bytes from {2} to old VGS + new display (total {3} bytes)." -f `
            $datagramCount, $bytes.Length, $remote, $totalBytes) -ForegroundColor Green
    }
} catch {
    Write-Host ""
    Write-Host "UDP RELAY FAILED: $($_.Exception.GetBaseException().Message)" -ForegroundColor Red
    Write-Host "Stop REcomDC, restore the original REcom01.cfg, then restart REcomDC." -ForegroundColor Yellow
    exit 1
} finally {
    if ($trace) {
        $trace.WriteLine("Relay ended: datagrams=$datagramCount bytes=$totalBytes")
        $trace.Dispose()
    }
    if ($writer) { $writer.Dispose() }
    elseif ($capture) { $capture.Dispose() }
    if ($forwardUdp) { $forwardUdp.Dispose() }
    if ($udp) { $udp.Dispose() }
}

Write-Host ""
if ($datagramCount -gt 0) {
    Write-Host "UDP RELAY TEST COMPLETE" -ForegroundColor Green
    Write-Host "Forwarded $datagramCount datagrams ($totalBytes bytes) to old VGS and the new display."
    Write-Host "Capture files: $capturePrefix.*"
    Write-Host "Stop REcomDC before closing this relay or restoring the original configuration." -ForegroundColor Yellow
    exit 0
}

Write-Host "UDP RELAY TEST ENDED WITHOUT RECEIVING DATA." -ForegroundColor Red
Write-Host "Confirm REcomDC was restarted with the prepared UDP port-$ListenPort configuration." -ForegroundColor Yellow
exit 1

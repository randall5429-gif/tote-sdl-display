[CmdletBinding()]
param(
    [ValidateRange(1, 65535)]
    [int]$Port = 1235,
    [ValidateRange(10, 86400)]
    [int]$DurationSeconds = 120,
    [string]$OutputDirectory = "",
    [switch]$ConfirmUdpFeedTest
)

$ErrorActionPreference = "Stop"
$scriptDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
if ([string]::IsNullOrWhiteSpace($OutputDirectory)) {
    $OutputDirectory = Join-Path $scriptDirectory "data\recom-udp-probe"
}

$udp = $null
$binaryWriter = $null
$traceWriter = $null

function Format-HexPreview {
    param([byte[]]$Bytes)

    $previewCount = [Math]::Min(128, $Bytes.Length)
    $hex = New-Object System.Collections.Generic.List[string]
    $ascii = New-Object System.Text.StringBuilder
    for ($index = 0; $index -lt $previewCount; $index++) {
        $value = $Bytes[$index]
        $hex.Add($value.ToString("X2"))
        if ($value -ge 32 -and $value -le 126) {
            [void]$ascii.Append([char]$value)
        } else {
            [void]$ascii.Append(".")
        }
    }

    [pscustomobject]@{
        Hex = $hex -join " "
        Ascii = $ascii.ToString()
        Truncated = $Bytes.Length -gt $previewCount
    }
}

try {
    Write-Host ""
    Write-Host "=====================================" -ForegroundColor Cyan
    Write-Host " RECOM UDP DIRECT FEED PROBE" -ForegroundColor Cyan
    Write-Host "=====================================" -ForegroundColor Cyan
    Write-Host "Run this on: VGS PC (192.0.2.74)"
    Write-Host "Listening on: UDP 0.0.0.0:$Port"
    Write-Host "Maximum duration: $DurationSeconds seconds"
    Write-Host ""
    Write-Host "The old VGS must be CLOSED while this probe owns UDP port $Port." -ForegroundColor Yellow
    Write-Host "Keep REcomDC running with its original configuration." -ForegroundColor Yellow
    Write-Host "This probe sends no datagrams and changes no configuration." -ForegroundColor Yellow

    if (-not $ConfirmUdpFeedTest) {
        Write-Host ""
        $confirmation = Read-Host "Type UDP FEED TEST to open the receiver"
        if ($confirmation -cne "UDP FEED TEST") {
            Write-Host "Probe cancelled. No UDP socket was opened." -ForegroundColor Yellow
            exit 2
        }
    }

    New-Item -ItemType Directory -Path $OutputDirectory -Force | Out-Null
    $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    $binaryPath = Join-Path $OutputDirectory "recom-udp-$stamp.bin"
    $tracePath = Join-Path $OutputDirectory "recom-udp-$stamp.txt"

    $udp = New-Object System.Net.Sockets.UdpClient([System.Net.Sockets.AddressFamily]::InterNetwork)
    $udp.ExclusiveAddressUse = $true
    $udp.Client.SetSocketOption(
        [System.Net.Sockets.SocketOptionLevel]::Socket,
        [System.Net.Sockets.SocketOptionName]::ReuseAddress,
        $false
    )
    $udp.Client.Bind((New-Object System.Net.IPEndPoint([System.Net.IPAddress]::Any, $Port)))
    $udp.Client.ReceiveTimeout = 1000

    $binaryStream = [System.IO.File]::Open(
        $binaryPath,
        [System.IO.FileMode]::CreateNew,
        [System.IO.FileAccess]::Write,
        [System.IO.FileShare]::Read
    )
    $binaryWriter = New-Object System.IO.BinaryWriter($binaryStream)
    $traceWriter = New-Object System.IO.StreamWriter($tracePath, $false, [System.Text.Encoding]::UTF8)
    $traceWriter.AutoFlush = $true

    Write-Host ""
    Write-Host "UDP RECEIVER READY" -ForegroundColor Green
    Write-Host "Waiting for REcom datagrams on UDP port $Port ..."

    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $remote = New-Object System.Net.IPEndPoint([System.Net.IPAddress]::Any, 0)
    [long]$totalBytes = 0
    [int]$datagrams = 0
    [int]$lastStatusSecond = -1

    while ($watch.Elapsed.TotalSeconds -lt $DurationSeconds) {
        try {
            $bytes = $udp.Receive([ref]$remote)
        } catch [System.Net.Sockets.SocketException] {
            if ($_.Exception.SocketErrorCode -ne [System.Net.Sockets.SocketError]::TimedOut) {
                throw
            }

            $elapsedSecond = [int][Math]::Floor($watch.Elapsed.TotalSeconds)
            if ($elapsedSecond -ne $lastStatusSecond -and $elapsedSecond -gt 0 -and ($elapsedSecond % 15) -eq 0) {
                $remaining = [Math]::Max(0, $DurationSeconds - $elapsedSecond)
                Write-Host "Still waiting for UDP feed ($remaining seconds remaining)..."
                $lastStatusSecond = $elapsedSecond
            }
            continue
        }

        $receivedAt = Get-Date
        $datagrams++
        $totalBytes += $bytes.Length

        # Capture format: Int64 UTC ticks, Int32 datagram length, then datagram bytes.
        $binaryWriter.Write($receivedAt.ToUniversalTime().Ticks)
        $binaryWriter.Write([int]$bytes.Length)
        $binaryWriter.Write($bytes)
        $binaryWriter.Flush()

        $preview = Format-HexPreview -Bytes $bytes
        $traceWriter.WriteLine(("[{0:yyyy-MM-dd HH:mm:ss.fff}] datagram={1} remote={2} bytes={3}" -f
            $receivedAt, $datagrams, $remote, $bytes.Length))
        $traceWriter.WriteLine("HEX   " + $preview.Hex + $(if ($preview.Truncated) { " ..." } else { "" }))
        $traceWriter.WriteLine("ASCII " + $preview.Ascii + $(if ($preview.Truncated) { " ..." } else { "" }))
        $traceWriter.WriteLine("")

        Write-Host ("Received UDP datagram {0}: {1} bytes from {2} (total {3} bytes)." -f
            $datagrams, $bytes.Length, $remote, $totalBytes) -ForegroundColor Green
    }

    Write-Host ""
    if ($datagrams -gt 0) {
        Write-Host "SUCCESS: Received $datagrams REcom UDP datagrams totaling $totalBytes bytes." -ForegroundColor Green
        Write-Host "Binary capture: $binaryPath"
        Write-Host "Readable trace: $tracePath"
        exit 0
    }

    Write-Host "PROBE FAILED: No UDP datagrams arrived within $DurationSeconds seconds." -ForegroundColor Red
    Write-Host "Confirm the old VGS is closed, REcomDC is running, and VIDEO Msg entries are updating." -ForegroundColor Yellow
    exit 1
} catch {
    Write-Host ""
    Write-Host "PROBE FAILED: $($_.Exception.GetBaseException().Message)" -ForegroundColor Red
    Write-Host "No REcom or VGS configuration was changed." -ForegroundColor Yellow
    exit 1
} finally {
    if ($traceWriter) { $traceWriter.Dispose() }
    if ($binaryWriter) { $binaryWriter.Dispose() }
    if ($udp) { $udp.Dispose() }
}

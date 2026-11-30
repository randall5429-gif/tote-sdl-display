param(
    [string]$ExpectedLocalAddress = "192.0.2.74",
    [string]$SdlLabel = "SDL 2",
    [ValidateSet("client", "listen")]
    [string]$SdlMode = "client",
    [string]$SdlHost = "127.0.0.1",
    [int]$SdlPort = 4002,
    [string]$SdlRemoteHost = "203.0.113.100",
    [int]$SdlRemotePort = 5002,
    [int]$UdpPort = 1236,
    [string]$RecomAddress = "192.0.2.74",
    [int]$SdlWaitSeconds = 20,
    [int]$UdpWaitSeconds = 30
)

$ErrorActionPreference = "Stop"
$sdlConnected = $false
$sdlData = $false
$udpData = $false

$localAddresses = @(
    [Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() |
        ForEach-Object { $_.GetIPProperties().UnicastAddresses } |
        ForEach-Object { $_.Address } |
        Where-Object { $_.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetwork } |
        ForEach-Object { $_.ToString() }
)

if ($ExpectedLocalAddress -and $ExpectedLocalAddress -notin $localAddresses) {
    Write-Host ""
    Write-Host "WRONG COMPUTER" -ForegroundColor Red
    Write-Host "This test must run on the VGS PC at $ExpectedLocalAddress." -ForegroundColor Yellow
    Write-Host "This computer has: $($localAddresses -join ', ')"
    exit 2
}

function Read-BigEndianUInt32 {
    param([byte[]]$Bytes, [int]$Offset)
    return [uint32](
        ([uint32]$Bytes[$Offset] -shl 24) -bor
        ([uint32]$Bytes[$Offset + 1] -shl 16) -bor
        ([uint32]$Bytes[$Offset + 2] -shl 8) -bor
        [uint32]$Bytes[$Offset + 3]
    )
}

Write-Host ""
Write-Host "======================================" -ForegroundColor Cyan
Write-Host " RSTC SDL AND RECOM UDP TEST" -ForegroundColor Cyan
Write-Host "======================================" -ForegroundColor Cyan
if ($SdlMode -eq "listen") {
    Write-Host "${SdlLabel}: TCP 0.0.0.0:$SdlPort (incoming from Test PC)"
} else {
    Write-Host "${SdlLabel}: TCP $SdlHost`:$SdlPort (local TCP2TCP)"
}
Write-Host "REcom: UDP $RecomAddress -> this VGS PC:$UdpPort"
Write-Host ""
Write-Host "Stop the Tote Display first. This test temporarily uses $SdlLabel and UDP $UdpPort." -ForegroundColor Yellow
Write-Host ""

$tcp = $null
$listener = $null
try {
    if ($SdlMode -eq "listen") {
        $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Any, $SdlPort)
        $listener.Start()
        Write-Host "[SDL] Waiting for $SdlLabel on TCP port $SdlPort..."
        $accept = $listener.BeginAcceptTcpClient($null, $null)
        if (-not $accept.AsyncWaitHandle.WaitOne($SdlWaitSeconds * 1000)) {
            throw "no relay connection arrived within $SdlWaitSeconds seconds"
        }
        $tcp = $listener.EndAcceptTcpClient($accept)
        Write-Host "[SDL] PASS - relay connected from $($tcp.Client.RemoteEndPoint)." -ForegroundColor Green
    } else {
        $tcp = [Net.Sockets.TcpClient]::new()
        Write-Host "[SDL] Connecting to local TCP2TCP $SdlLabel..."
        $connect = $tcp.BeginConnect($SdlHost, $SdlPort, $null, $null)
        if (-not $connect.AsyncWaitHandle.WaitOne(5000)) {
            throw "connection timed out after 5 seconds"
        }
        $tcp.EndConnect($connect)
        Write-Host "[SDL] PASS - connected to $SdlHost`:$SdlPort." -ForegroundColor Green
    }
    $sdlConnected = $true

    $stream = $tcp.GetStream()
    $stream.ReadTimeout = $SdlWaitSeconds * 1000
    $buffer = New-Object byte[] 65536
    Write-Host "[SDL] Waiting up to $SdlWaitSeconds seconds for pool data..."
    try {
        $received = $stream.Read($buffer, 0, $buffer.Length)
        if ($received -gt 0) {
            $sdlData = $true
            Write-Host "[SDL] PASS - received $received bytes." -ForegroundColor Green
        } else {
            Write-Host "[SDL] FAIL - TCP2TCP closed the connection without sending data." -ForegroundColor Red
        }
    } catch [System.IO.IOException] {
        Write-Host "[SDL] FAIL - connected, but no pool data arrived within $SdlWaitSeconds seconds." -ForegroundColor Red
        if ($SdlMode -eq "listen") {
            Write-Host "      Confirm the Test PC relay is receiving bytes from Randal SDL on TCP 7001." -ForegroundColor Yellow
        } else {
            Write-Host "      Confirm $SdlLabel connects outward to ${SdlRemoteHost}:$SdlRemotePort." -ForegroundColor Yellow
        }
    }
} catch {
    Write-Host "[SDL] FAIL - $($_.Exception.Message)" -ForegroundColor Red
    if ($SdlMode -eq "listen") {
        Write-Host "      Start the Randal SDL relay on the Test PC and allow VGS TCP $SdlPort inbound." -ForegroundColor Yellow
    } else {
        Write-Host "      Confirm TCP2TCP $SdlLabel is listening locally on port $SdlPort." -ForegroundColor Yellow
    }
} finally {
    if ($tcp) { $tcp.Close() }
    if ($listener) { $listener.Stop() }
}

Write-Host ""
$udp = $null
try {
    $udp = [Net.Sockets.UdpClient]::new($UdpPort)
    Write-Host "[UDP] Listening for REcom on UDP port $UdpPort for up to $UdpWaitSeconds seconds..."
    $deadline = [DateTime]::UtcNow.AddSeconds($UdpWaitSeconds)
    while ([DateTime]::UtcNow -lt $deadline -and -not $udpData) {
        $remaining = [int][Math]::Max(1, ($deadline - [DateTime]::UtcNow).TotalMilliseconds)
        $receive = $udp.BeginReceive($null, $null)
        if (-not $receive.AsyncWaitHandle.WaitOne($remaining)) { break }
        $sender = [Net.IPEndPoint]::new([Net.IPAddress]::Any, 0)
        $packet = $udp.EndReceive($receive, [ref]$sender)
        if ($sender.Address.ToString() -ne $RecomAddress) {
            Write-Host "[UDP] Ignored $($packet.Length) bytes from unexpected sender $($sender.Address)." -ForegroundColor Yellow
            continue
        }
        if ($packet.Length -lt 9) {
            Write-Host "[UDP] Ignored a short $($packet.Length)-byte datagram from REcom." -ForegroundColor Yellow
            continue
        }
        $gdi = Read-BigEndianUInt32 $packet 0
        $declaredLength = Read-BigEndianUInt32 $packet 4
        $actualLength = $packet.Length - 8
        if ($gdi -notin 1, 2, 3 -or $declaredLength -ne $actualLength) {
            Write-Host "[UDP] Ignored malformed datagram: GDI $gdi, declared $declaredLength, actual $actualLength." -ForegroundColor Yellow
            continue
        }
        $udpData = $true
        Write-Host "[UDP] PASS - received valid GDI $gdi datagram ($actualLength payload bytes) from $RecomAddress." -ForegroundColor Green
    }
    if (-not $udpData) {
        Write-Host "[UDP] FAIL - no valid REcom datagram arrived within $UdpWaitSeconds seconds." -ForegroundColor Red
        Write-Host "      Confirm REcom sends GDI 1-3 to 192.0.2.74:$UdpPort." -ForegroundColor Yellow
    }
} catch {
    Write-Host "[UDP] FAIL - could not listen on UDP ${UdpPort}: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host "      Close Start.bat/the Tote Display if it is already using this port." -ForegroundColor Yellow
} finally {
    if ($udp) { $udp.Close() }
}

Write-Host ""
Write-Host "SUMMARY" -ForegroundColor Cyan
Write-Host ("$SdlLabel TCP connection : " + $(if ($sdlConnected) { "PASS" } else { "FAIL" })) -ForegroundColor $(if ($sdlConnected) { "Green" } else { "Red" })
Write-Host ("$SdlLabel pool data      : " + $(if ($sdlData) { "PASS" } else { "FAIL" })) -ForegroundColor $(if ($sdlData) { "Green" } else { "Red" })
Write-Host ("REcom UDP data       : " + $(if ($udpData) { "PASS" } else { "FAIL" })) -ForegroundColor $(if ($udpData) { "Green" } else { "Red" })

if ($sdlConnected -and $sdlData -and $udpData) { exit 0 }
exit 1

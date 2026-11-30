$ErrorActionPreference = "Stop"

try {
    $targetProcesses = @(Get-Process -ErrorAction SilentlyContinue |
        Where-Object { $_.ProcessName -match '(?i)vgs|recom' })
    $targetPids = @($targetProcesses | ForEach-Object { $_.Id })

    Write-Host "Detected VGS / REcom processes" -ForegroundColor Cyan
    if ($targetProcesses) {
        $targetProcesses |
            Select-Object Id, ProcessName, Path |
            Format-Table -AutoSize
    } else {
        Write-Host "  None detected" -ForegroundColor Yellow
    }

    $tcpRows = Get-NetTCPConnection -ErrorAction SilentlyContinue |
        Where-Object {
            $_.LocalPort -eq 1235 -or
            $_.RemotePort -eq 1235 -or
            $targetPids -contains $_.OwningProcess
        }

    Write-Host ""
    Write-Host "TCP endpoints on port 1235 or owned by VGS / REcom" -ForegroundColor Cyan
    if (-not $tcpRows) {
        Write-Host "  None"
    } else {
        $tcpResult = foreach ($row in $tcpRows) {
            $processName = try {
                (Get-Process -Id $row.OwningProcess -ErrorAction Stop).ProcessName
            } catch {
                "?"
            }

            [pscustomobject]@{
                Protocol = "TCP"
                Local    = "{0}:{1}" -f $row.LocalAddress, $row.LocalPort
                Remote   = "{0}:{1}" -f $row.RemoteAddress, $row.RemotePort
                State    = $row.State
                PID      = $row.OwningProcess
                Process  = $processName
            }
        }

        $tcpResult |
            Sort-Object State, Process, Local |
            Format-Table -AutoSize
    }

    Write-Host ""
    Write-Host "UDP endpoints on port 1235 or owned by VGS / REcom" -ForegroundColor Cyan
    $udpRows = Get-NetUDPEndpoint -ErrorAction SilentlyContinue |
        Where-Object {
            $_.LocalPort -eq 1235 -or
            $targetPids -contains $_.OwningProcess
        }

    if (-not $udpRows) {
        Write-Host "  None" -ForegroundColor Yellow
        exit 0
    }

    $udpResult = foreach ($row in $udpRows) {
        $processName = try {
            (Get-Process -Id $row.OwningProcess -ErrorAction Stop).ProcessName
        } catch {
            "?"
        }

        [pscustomobject]@{
            Protocol = "UDP"
            Local    = "{0}:{1}" -f $row.LocalAddress, $row.LocalPort
            PID      = $row.OwningProcess
            Process  = $processName
        }
    }

    $udpResult |
        Sort-Object Process, Local |
        Format-Table -AutoSize
} catch {
    Write-Host "Port diagnostic failed: $($_.Exception.GetBaseException().Message)" -ForegroundColor Red
    exit 1
}

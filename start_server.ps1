param([switch]$NoPause)

$ErrorActionPreference = "Stop"
$ProjectRoot = $PSScriptRoot
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$DisplayLauncher = Join-Path $ProjectRoot "launch_displays.ps1"
$PowerShellPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"

function Wait-OnFailure {
    if (-not $NoPause) {
        Write-Host ""
        Read-Host "Press Enter to close"
    }
}

function Test-PythonCommand {
    param(
        [string]$Path,
        [string]$Code = "import sys"
    )
    $previousPreference = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $Path -c $Code 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = $previousPreference
    }
}

function Find-Python {
    $candidates = New-Object System.Collections.Generic.List[string]

    # Prefer real executables already visible on PATH. WindowsApps entries are
    # Microsoft Store aliases and may exist even when they cannot be launched.
    foreach ($commandName in @("python.exe", "python3.exe")) {
        Get-Command $commandName -All -ErrorAction SilentlyContinue |
            Where-Object { $_.Source -and $_.Source -notlike "*\Microsoft\WindowsApps\*" } |
            ForEach-Object { $candidates.Add($_.Source) }
    }

    # Current python.org/Python Install Manager layout.
    if ($env:LocalAppData) {
        $candidates.Add((Join-Path $env:LocalAppData "Python\bin\python.exe"))
        $pythonRoot = Join-Path $env:LocalAppData "Python"
        if (Test-Path -LiteralPath $pythonRoot) {
            Get-ChildItem -LiteralPath $pythonRoot -Directory -Filter "pythoncore-*" -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending |
                ForEach-Object { $candidates.Add((Join-Path $_.FullName "python.exe")) }
        }
    }

    # Traditional per-user and machine-wide python.org layouts.
    foreach ($base in @($env:LocalAppData, $env:ProgramFiles, ${env:ProgramFiles(x86)})) {
        if (-not $base) { continue }
        $programs = Join-Path $base "Programs\Python"
        if (Test-Path -LiteralPath $programs) {
            Get-ChildItem -LiteralPath $programs -Directory -Filter "Python3*" -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending |
                ForEach-Object { $candidates.Add((Join-Path $_.FullName "python.exe")) }
        }
    }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) {
            if (Test-PythonCommand -Path $candidate) { return $candidate }
        }
    }
    return $null
}

function Install-PythonAutomatically {
    $winget = Get-Command "winget.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $winget -or -not $winget.Source) {
        throw "Python 3 is missing and Windows Package Manager (winget) is unavailable. Install Python from python.org, then run Start.bat again."
    }

    Write-Host "Python 3 was not found. Installing it automatically for this Windows user..." -ForegroundColor Yellow
    $packageIds = @("Python.Python.3.14", "Python.Python.3.13", "Python.Python.3.12")
    foreach ($packageId in $packageIds) {
        Write-Host "Trying $packageId through Windows Package Manager..." -ForegroundColor Yellow
        & $winget.Source install `
            --id $packageId `
            --exact `
            --source winget `
            --scope user `
            --architecture x64 `
            --silent `
            --disable-interactivity `
            --accept-package-agreements `
            --accept-source-agreements

        $installed = Find-Python
        if ($installed) {
            Write-Host "Python installation completed." -ForegroundColor Green
            return $installed
        }
        Write-Host "$packageId was not installed successfully; trying the next supported version." -ForegroundColor Yellow
    }

    throw "Automatic Python installation failed. Check this PC's internet connection and winget access, then run Start.bat again."
}

function Test-Port {
    param([int]$Port)
    $listener = $null
    try {
        $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, $Port)
        $listener.Start()
        return $true
    } catch {
        return $false
    } finally {
        if ($listener) { $listener.Stop() }
    }
}

function Test-UdpPort {
    param([int]$Port)
    $client = $null
    try {
        $client = [Net.Sockets.UdpClient]::new($Port)
        return $true
    } catch {
        return $false
    } finally {
        if ($client) { $client.Dispose() }
    }
}

try {
    Set-Location -LiteralPath $ProjectRoot
    Write-Host ""
    Write-Host "======================================" -ForegroundColor Cyan
    Write-Host " RSTC TOTE DISPLAY (REcom + SDL)" -ForegroundColor Cyan
    Write-Host "======================================" -ForegroundColor Cyan

    $VenvHealthy = $false
    if (Test-Path -LiteralPath $VenvPython) {
        $VenvHealthy = Test-PythonCommand -Path $VenvPython
    }
    if (-not $VenvHealthy) {
        $SystemPython = Find-Python
        if (-not $SystemPython) {
            $SystemPython = Install-PythonAutomatically
        }
        if (Test-Path -LiteralPath ".venv") {
            Remove-Item -LiteralPath ".venv" -Recurse -Force
        }
        Write-Host "Creating the local Python environment..." -ForegroundColor Yellow
        & $SystemPython -m venv ".venv"
        if ($LASTEXITCODE -ne 0) { throw "Could not create the Python environment." }
    }

    if (-not (Test-PythonCommand -Path $VenvPython -Code "import flask, waitress")) {
        Write-Host "Installing required packages..." -ForegroundColor Yellow
        & $VenvPython -m pip install -r "requirements.txt"
        if ($LASTEXITCODE -ne 0) { throw "Package installation failed." }
    }

    if (-not $env:TOTE_TCP_HOST) { $env:TOTE_TCP_HOST = "0.0.0.0" }
    if (-not $env:TOTE_TCP_PORT) { $env:TOTE_TCP_PORT = "7002" }
    if (-not $env:TOTE_SDL_MODE) { $env:TOTE_SDL_MODE = "listen" }
    if (-not $env:TOTE_RECOM_UDP_HOST) { $env:TOTE_RECOM_UDP_HOST = "0.0.0.0" }
    if (-not $env:TOTE_RECOM_UDP_PORT) { $env:TOTE_RECOM_UDP_PORT = "1236" }
    if (-not $env:TOTE_RECOM_ALLOWED_IP) { $env:TOTE_RECOM_ALLOWED_IP = "192.0.2.74" }
    if (-not $env:TOTE_HTTP_HOST) { $env:TOTE_HTTP_HOST = "0.0.0.0" }
    if (-not $env:TOTE_HTTP_PORT) { $env:TOTE_HTTP_PORT = "8010" }
    if (-not $env:TOTE_DISPLAY_SOURCE) { $env:TOTE_DISPLAY_SOURCE = "upstream" }
    if ($env:TOTE_DISPLAY_SOURCE -notin @("upstream", "recom")) { throw "TOTE_DISPLAY_SOURCE must be upstream or recom." }
    if (-not $env:TOTE_UPSTREAM_UDP_PORT) { $env:TOTE_UPSTREAM_UDP_PORT = "1237" }

    if ($env:TOTE_SDL_MODE -ne "client" -and -not (Test-Port ([int]$env:TOTE_TCP_PORT))) { throw "TCP port $($env:TOTE_TCP_PORT) is already in use." }
    if (-not (Test-UdpPort ([int]$env:TOTE_RECOM_UDP_PORT))) { throw "REcom UDP port $($env:TOTE_RECOM_UDP_PORT) is already in use." }
    if (-not (Test-Port ([int]$env:TOTE_HTTP_PORT))) { throw "Web port $($env:TOTE_HTTP_PORT) is already in use." }
    if ($env:TOTE_DISPLAY_SOURCE -eq "upstream" -and -not (Test-UdpPort ([int]$env:TOTE_UPSTREAM_UDP_PORT))) { throw "Direct tote UDP port $($env:TOTE_UPSTREAM_UDP_PORT) is already in use." }

    Write-Host ""
    if ($env:TOTE_SDL_MODE -eq "client") {
        Write-Host "SDL 2 source:  $($env:TOTE_SDL_REMOTE_HOST):$($env:TOTE_SDL_REMOTE_PORT) (local TCP2TCP)" -ForegroundColor Green
    } else {
        Write-Host "Randal SDL:    $($env:TOTE_TCP_HOST):$($env:TOTE_TCP_PORT) (listening for Tcp2Tcp)" -ForegroundColor Green
    }
    Write-Host "REcom receiver: $($env:TOTE_RECOM_UDP_HOST):$($env:TOTE_RECOM_UDP_PORT) (sender $($env:TOTE_RECOM_ALLOWED_IP))" -ForegroundColor Green
    Write-Host "Display source: $($env:TOTE_DISPLAY_SOURCE)" -ForegroundColor Green
    if ($env:TOTE_DISPLAY_SOURCE -eq "upstream") {
        Write-Host "Direct tote bus: 127.0.0.1:$($env:TOTE_UPSTREAM_UDP_PORT) (start the updated capture-forwarder on this PC)" -ForegroundColor Green
    }
    if ($env:TOTE_DISPLAY_SOURCE -eq "upstream") {
        Write-Host "REcom capture:  disabled (upstream mode; receiver is diagnostics only)" -ForegroundColor Green
    } else {
        Write-Host "REcom capture:  $ProjectRoot\data\captures\*.recom.jsonl (every datagram; fallback mode)" -ForegroundColor Green
    }
    Write-Host "SDL capture:    $ProjectRoot\data\captures\*.sdl.jsonl (every meeting and message type)" -ForegroundColor Green
    Write-Host "Result history: $ProjectRoot\data\recom-result-history.json" -ForegroundColor Green
    Write-Host "Operator panel: http://127.0.0.1:$($env:TOTE_HTTP_PORT)/panel" -ForegroundColor Green
    Write-Host "First display:  http://127.0.0.1:$($env:TOTE_HTTP_PORT)/display/tv1" -ForegroundColor Green
    if ($env:TOTE_LAUNCH_DISPLAYS -ne "0" -and (Test-Path -LiteralPath $DisplayLauncher)) {
        $LauncherArguments = @(
            "-NoProfile",
            "-ExecutionPolicy", "Bypass",
            "-WindowStyle", "Hidden",
            "-File", "`"$DisplayLauncher`"",
            "-BaseUrl", "http://127.0.0.1:$($env:TOTE_HTTP_PORT)"
        )
        Start-Process -FilePath $PowerShellPath -ArgumentList $LauncherArguments -WindowStyle Hidden | Out-Null
        Write-Host "Display launcher: automatic (Windows Displays 1-4)" -ForegroundColor Green
    } else {
        Write-Host "Display launcher: disabled" -ForegroundColor Yellow
    }
    Write-Host ""
    & $VenvPython "app.py"
    if ($LASTEXITCODE -ne 0) { throw "The server stopped with exit code $LASTEXITCODE." }
} catch {
    Write-Host ""
    Write-Host "START FAILED" -ForegroundColor Red
    Write-Host $_.Exception.Message -ForegroundColor Red
    Wait-OnFailure
    exit 1
}

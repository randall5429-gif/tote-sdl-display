# Shared by launch_displays.ps1 and open_channel_display.ps1: which monitor
# is the operator panel and which are the public TV outputs.
#
# Monitors follow their Windows display number, not their position: the
# primary monitor (normally display 1) is the operator panel, and the others,
# in display-number order, are TV7, TV8 and TV9, the public screens for GDI 1-3.
# Laid out 1 4 2 3 from left to right, they open PANEL TV9 TV7 TV8. Windows may
# skip numbers (the VGS PC reported DISPLAY1, 5, 7 and 8 on 28/9), so the order
# counts, not the number itself. The main-venue (TV1-TV3) and mixed-venue
# (TV4-TV6) screens are not given a monitor; they are opened by URL or in
# /display/all.

$TvChannels = @("tv7", "tv8", "tv9")

function Get-DisplayRoles {
    param([array]$Displays)
    $panel = $Displays | Where-Object { $_.primary } | Select-Object -First 1
    if (-not $panel) {
        $panel = $Displays | Sort-Object { [int]$_.display_number } | Select-Object -First 1
    }
    $tvs = @($Displays |
        Where-Object { $_ -ne $panel } |
        Sort-Object { [int]$_.display_number }, { [int]$_.bounds.x }, { [int]$_.bounds.y })
    return [pscustomobject]@{ panel = $panel; tvs = $tvs }
}

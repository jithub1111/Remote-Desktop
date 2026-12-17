# Update a running Remote Desktop host in place, from a remote session.
# Keeps the same file path (so Windows Firewall keeps allowing it), the PIN and settings.
# The remote connection drops for a few seconds while the app restarts.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'  # the progress bar makes downloads very slow
[Net.ServicePointManager]::SecurityProtocol = 'Tls12'
$url = 'https://github.com/jithub1111/Remote-Desktop/releases/latest/download/RemoteDesktopHost.exe'
$path = (Get-Process RemoteDesktopHost -ErrorAction SilentlyContinue | Where-Object Path | Select-Object -First 1).Path
if (-not $path) { $path = "$env:LOCALAPPDATA\Programs\Remote Desktop\RemoteDesktopHost.exe" }
$tmp = "$env:TEMP\RemoteDesktopHost-new.exe"
Write-Host "Downloading the newest Remote Desktop..."
Invoke-WebRequest $url -OutFile $tmp -UseBasicParsing
if ((Get-Item $tmp).Length -lt 5MB) { throw 'The download was incomplete; nothing was changed.' }
try {
    Stop-Process -Name RemoteDesktopHost -Force -ErrorAction SilentlyContinue
    for ($i = 0; $i -lt 30; $i++) {
        try { Copy-Item $tmp $path -Force; break } catch { Start-Sleep -Seconds 1 }
    }
} finally {
    # Always start it again, new or old, so the PC stays reachable.
    Start-Process $path -ArgumentList '--minimized'
}

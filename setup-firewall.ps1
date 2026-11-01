$ErrorActionPreference = 'Stop'
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
    Write-Host 'Dieses Skript braucht Administratorrechte: PowerShell als Administrator oeffnen und es dort starten.' -ForegroundColor Red
    exit 1
}
Set-Location $PSScriptRoot
$py = Join-Path $PSScriptRoot 'venv\Scripts\python.exe'
if (-not (Test-Path $py)) { Write-Host 'Zuerst setup.ps1 ausfuehren.' -ForegroundColor Red; exit 1 }
$port = [int](& $py -c "from config import load_settings; print(load_settings().port)")
$name = 'IPTV Cast Web UI'
Get-NetFirewallRule -DisplayName $name -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName $name -Direction Inbound -Protocol TCP -LocalPort $port `
    -Action Allow -Profile Any -RemoteAddress LocalSubnet | Out-Null
Write-Host "Firewall-Regel '$name' fuer TCP $port (nur lokale Subnetze) angelegt."

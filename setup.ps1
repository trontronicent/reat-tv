# Einmalige Einrichtung: legt die Python-Umgebung (venv) an, installiert die Pakete und prueft ffmpeg.
# Aufruf: powershell -ExecutionPolicy Bypass -File setup.ps1
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

# Python 3.10 oder neuer: erst der Python-Launcher "py", dann "python"
$found = $null
foreach ($cand in @(@('py', '-3'), @('python'))) {
    $exe = Get-Command $cand[0] -ErrorAction SilentlyContinue
    if (-not $exe) { continue }
    $extra = @($cand | Select-Object -Skip 1)
    $v = & $exe.Source @extra -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
    if ($LASTEXITCODE -eq 0 -and [version]$v -ge [version]'3.10') { $found = @($exe.Source) + $extra; break }
}
if (-not $found) {
    Write-Host 'Python 3.10 oder neuer wurde nicht gefunden.' -ForegroundColor Red
    Write-Host 'Installieren: winget install Python.Python.3.12   (danach ein neues Fenster oeffnen) oder https://www.python.org/downloads/'
    exit 1
}

$venvPy = Join-Path $PSScriptRoot 'venv\Scripts\python.exe'
if (-not (Test-Path $venvPy)) {
    Write-Host "Lege die Python-Umgebung an ($($found -join ' ')) ..."
    & $found[0] @($found | Select-Object -Skip 1) -m venv venv
    if ($LASTEXITCODE -ne 0) { Write-Host 'Die Python-Umgebung liess sich nicht anlegen.' -ForegroundColor Red; exit 1 }
}
Write-Host 'Installiere die Pakete (kann einige Minuten dauern) ...'
& $venvPy -m pip install --disable-pip-version-check -r requirements.txt
if ($LASTEXITCODE -ne 0) {
    Write-Host 'Die Pakete liessen sich nicht installieren (Internetverbindung? Der Fehler steht oben).' -ForegroundColor Red
    exit 1
}

$ff = if ($env:IPTV_FFMPEG) { $env:IPTV_FFMPEG } else { 'ffmpeg' }
if (-not (Get-Command $ff -ErrorAction SilentlyContinue)) {
    Write-Host ''
    Write-Host 'ffmpeg wurde nicht gefunden. Ohne ffmpeg gibt es kein Neukodieren, kein Uebergangsbild und kein Plex.' -ForegroundColor Yellow
    Write-Host 'Installieren: winget install Gyan.FFmpeg   (danach ein neues Fenster oeffnen)'
}
Write-Host ''
Write-Host 'Fertig. Starten mit: powershell -ExecutionPolicy Bypass -File start.ps1' -ForegroundColor Green

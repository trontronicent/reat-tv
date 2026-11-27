# PC-Bildschirm fuer Zuschauer: startet den Bildschirm-Helfer (app/screenhelper.py) in deiner Windows-Sitzung.
# Nur wenn er laeuft, kann die Reat TV App den Bildschirm samt Ton zeigen (Tab "PC-Bildschirm"). Aufgenommen wird
# nur, solange ein Geraet zuschaut; ffmpeg endet, sobald es den Bildschirm verlaesst.
#
#   screen-helper.ps1               starten (im Hintergrund, ohne Fenster)
#   screen-helper.ps1 -Stop         beenden
#   screen-helper.ps1 -Autostart    zusaetzlich bei jeder Anmeldung starten (Aufgabe "ReatTV Bildschirm")
#   screen-helper.ps1 -NoAutostart  diese Aufgabe wieder entfernen
#
# Der Reat-TV-Server selbst kann das nicht: er laeuft in Sitzung 0, wo Windows weder den Desktop noch den Ton zeigt.
param([switch]$Stop, [switch]$Autostart, [switch]$NoAutostart)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$task = 'ReatTV Bildschirm'
$pyw = Join-Path $PSScriptRoot 'venv\Scripts\pythonw.exe'

function Get-Helper {
    Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe' OR Name = 'python.exe'" |
        Where-Object { $_.CommandLine -match 'app\.screenhelper' }
}

if ($NoAutostart) {
    if (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $task -Confirm:$false
        Write-Host "Autostart entfernt."
    }
    return
}
if ($Stop) {
    $h = @(Get-Helper)
    $h | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    Write-Host ("Bildschirm-Helfer beendet ({0} Prozess(e))." -f $h.Count)
    return
}
if (-not (Test-Path $pyw)) {
    Write-Host 'Die Python-Umgebung fehlt. Zuerst einrichten: powershell -ExecutionPolicy Bypass -File setup.ps1' -ForegroundColor Red
    exit 1
}
& (Join-Path $PSScriptRoot 'venv\Scripts\python.exe') -c "import pyaudiowpatch" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host 'Fuer den Ton fehlt PyAudioWPatch:' -ForegroundColor Yellow
    Write-Host "  & '$PSScriptRoot\venv\Scripts\python.exe' -m pip install PyAudioWPatch"
    exit 1
}
if ($Autostart) {
    $action = New-ScheduledTaskAction -Execute $pyw -Argument '-m app.screenhelper' -WorkingDirectory $PSScriptRoot
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    # Interactive: nur in der angemeldeten Sitzung, denn nur dort sind Desktop und Ton sichtbar
    $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries
    Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
    Write-Host "Autostart eingerichtet (Aufgabe '$task')."
}
if (Get-Helper) {
    Write-Host 'Der Bildschirm-Helfer laeuft schon.'
    return
}
Start-Process -FilePath $pyw -ArgumentList '-m', 'app.screenhelper' -WorkingDirectory $PSScriptRoot -WindowStyle Hidden
Write-Host 'Bildschirm-Helfer gestartet: In der Reat TV App auf "PC-Bildschirm" gehen. Log: data\logs\screen-helper.log'

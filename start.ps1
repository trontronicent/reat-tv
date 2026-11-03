$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
# Persoenliche Einstellungen, die nicht ins Git gehoeren (z. B. $env:IPTV_LOGO_CONTACT = '...'): start.local.ps1
$local = Join-Path $PSScriptRoot 'start.local.ps1'
if (Test-Path $local) { . $local }
$py = Join-Path $PSScriptRoot 'venv\Scripts\python.exe'
if (-not (Test-Path $py)) {
    Write-Host 'Die Python-Umgebung fehlt. Zuerst einrichten: powershell -ExecutionPolicy Bypass -File setup.ps1' -ForegroundColor Red
    exit 1
}
$ports = & $py -c "from config import load_settings; s = load_settings(); print(s.port, s.app_port)"
if ($LASTEXITCODE -ne 0) { exit 1 }    # config.py hat die Meldung schon ausgegeben (z. B. ungueltiger IPTV_PORT)
$port, $appPort = $ports -split ' ' | ForEach-Object { [int]$_ }
if (-not (Get-Command ($(if ($env:IPTV_FFMPEG) { $env:IPTV_FFMPEG } else { 'ffmpeg' })) -ErrorAction SilentlyContinue)) {
    Write-Host 'Hinweis: ffmpeg wurde nicht gefunden (winget install Gyan.FFmpeg). Durchleiten geht, Neukodieren, Uebergangsbild und Plex nicht.' -ForegroundColor Yellow
}

# Weder die Aufgabenplanung ("Beenden") noch Strg+C beenden hier zuverlaessig den ganzen Baum: beide koennen
# dieses Fenster treffen und seine Kinder (uvicorn, den Vorposten) als Waise weiterlaufen lassen. Ein Job-Objekt
# mit "beim letzten Handle beenden" raeumt stattdessen das Betriebssystem selbst auf, sobald dieses Fenster weg
# ist - egal ob durch TerminateProcess von aussen oder einen normalen Prozess-Exit.
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
[StructLayout(LayoutKind.Sequential)]
public struct JOBOBJECT_BASIC_LIMIT_INFORMATION {
    public Int64 PerProcessUserTimeLimit; public Int64 PerJobUserTimeLimit; public UInt32 LimitFlags;
    public UIntPtr MinimumWorkingSetSize; public UIntPtr MaximumWorkingSetSize; public UInt32 ActiveProcessLimit;
    public UIntPtr Affinity; public UInt32 PriorityClass; public UInt32 SchedulingClass;
}
[StructLayout(LayoutKind.Sequential)]
public struct IO_COUNTERS {
    public UInt64 ReadOperationCount; public UInt64 WriteOperationCount; public UInt64 OtherOperationCount;
    public UInt64 ReadTransferCount; public UInt64 WriteTransferCount; public UInt64 OtherTransferCount;
}
[StructLayout(LayoutKind.Sequential)]
public struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION {
    public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation; public IO_COUNTERS IoInfo;
    public UIntPtr ProcessMemoryLimit; public UIntPtr JobMemoryLimit; public UIntPtr PeakProcessMemoryUsed; public UIntPtr PeakJobMemoryUsed;
}
public static class ReatJob {
    public const int JobObjectExtendedLimitInformation = 9;
    public const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000;
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern IntPtr CreateJobObject(IntPtr a, string lpName);
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool SetInformationJobObject(IntPtr hJob, int infoClass, ref JOBOBJECT_EXTENDED_LIMIT_INFORMATION lpJobObjectInfo, uint cb);
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool AssignProcessToJobObject(IntPtr hJob, IntPtr hProcess);
    public static IntPtr CreateKillOnCloseJob() {
        IntPtr job = CreateJobObject(IntPtr.Zero, null);
        var info = new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        SetInformationJobObject(job, JobObjectExtendedLimitInformation, ref info, (uint)Marshal.SizeOf(info));
        return job;
    }
}
'@
$job = [ReatJob]::CreateKillOnCloseJob()   # muss als offenes Handle am Leben bleiben, bis das Skript endet

# Der Vorposten haelt den oeffentlichen Port und bleibt beim Neustart der App bestehen (Plex behaelt so seine Sitzung)
$gateway = $null
$busy = Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue
if ($busy) {
    $cmd = (Get-CimInstance Win32_Process -Filter "ProcessId=$($busy[0].OwningProcess)").CommandLine
    if ($cmd -notmatch 'app\.gateway') {
        Write-Error "Port $port ist bereits belegt (PID $($busy[0].OwningProcess))."
        exit 1
    }
} else {
    $data = Join-Path $PSScriptRoot 'data'
    New-Item -ItemType Directory -Force $data | Out-Null
    $gateway = Start-Process -FilePath $py -ArgumentList '-m', 'app.gateway' -WorkingDirectory $PSScriptRoot -WindowStyle Hidden `
        -RedirectStandardError (Join-Path $data 'gateway.stderr.txt') -PassThru
    [void][ReatJob]::AssignProcessToJobObject($job, $gateway.Handle)
}
$busy = Get-NetTCPConnection -State Listen -LocalPort $appPort -ErrorAction SilentlyContinue
if ($busy) {
    Write-Error "Port $appPort (App) ist bereits belegt (PID $($busy[0].OwningProcess))."
    exit 1
}
Write-Host "Reat TV laeuft auf http://localhost:$port (und allen Adressen dieses PCs)"
$uvicorn = Start-Process -FilePath $py -ArgumentList '-m', 'uvicorn', 'app.asgi:app', '--host', '127.0.0.1', '--port', "$appPort" `
    -WorkingDirectory $PSScriptRoot -NoNewWindow -PassThru
[void][ReatJob]::AssignProcessToJobObject($job, $uvicorn.Handle)
try {
    Wait-Process -Id $uvicorn.Id
} finally {
    # Zweites Netz: Strg+C beendet dieses Fenster nicht in jedem Fall (nur die laufende Pipeline) - dann greift
    # das Job-Objekt oben nicht (sein Handle lebt ja weiter), hier wird trotzdem von Hand aufgeraeumt.
    if (-not $uvicorn.HasExited) { Stop-Process -Id $uvicorn.Id -Force -ErrorAction SilentlyContinue }
    if ($gateway -and -not $gateway.HasExited) { Stop-Process -Id $gateway.Id -Force -ErrorAction SilentlyContinue }
}

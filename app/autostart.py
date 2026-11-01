"""Windows-Autostart über die Aufgabenplanung: eine Aufgabe, die bei der Anmeldung `start.ps1` startet.

Die Aufgabe wird erst beim ersten Aktivieren angelegt; danach wird sie nur noch aktiviert oder deaktiviert.
Abgefragt wird per PowerShell mit JSON-Ausgabe, denn die Meldungen von schtasks sind übersetzt (deutsche Windows-Version).
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

TASK_NAME = "ReatTV"
ROOT = Path(__file__).resolve().parent.parent
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class AutostartError(Exception):
    pass


def supported() -> bool:
    return sys.platform == "win32"


def _q(text: str) -> str:
    """Für PowerShell in einfache Anführungszeichen setzen."""
    return "'" + text.replace("'", "''") + "'"


def _ps(script: str, run=subprocess.run) -> str:
    try:
        r = run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
                capture_output=True, timeout=60, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as e:
        raise AutostartError(str(e)) from e
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or b"").decode("utf-8", errors="replace").strip()
        raise AutostartError(msg.splitlines()[0] if msg else f"Exit {r.returncode}")
    return (r.stdout or b"").decode("utf-8", errors="replace").strip()


def status(name: str = TASK_NAME, run=subprocess.run) -> dict:
    """{"supported", "exists", "enabled"}"""
    if not supported():
        return {"supported": False, "exists": False, "enabled": False}
    out = _ps(f"$t = Get-ScheduledTask -TaskName {_q(name)} -ErrorAction SilentlyContinue; "
              "if ($t) { @{exists=$true; enabled=($t.State -ne 'Disabled')} | ConvertTo-Json -Compress } "
              "else { '{\"exists\":false,\"enabled\":false}' }", run)
    try:
        d = json.loads(out)
    except ValueError as e:
        raise AutostartError(out[:120]) from e
    return {"supported": True, "exists": bool(d.get("exists")), "enabled": bool(d.get("enabled"))}


def create_script(name: str, root: Path) -> str:
    start = str(root / "start.ps1")
    args = f'-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{start}"'
    return (
        "$u = \"$env:USERDOMAIN\\$env:USERNAME\"; "
        f"$a = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument {_q(args)} -WorkingDirectory {_q(str(root))}; "
        "$tr = New-ScheduledTaskTrigger -AtLogOn -User $u; $tr.Delay = 'PT20S'; "      # kurz warten, bis Netz und Desktop da sind
        "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable "
        "-ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew; "
        "$p = New-ScheduledTaskPrincipal -UserId $u -LogonType Interactive -RunLevel Limited; "
        f"Register-ScheduledTask -TaskName {_q(name)} -Action $a -Trigger $tr -Settings $s -Principal $p -Force | Out-Null")


def set_enabled(enabled: bool, name: str = TASK_NAME, root: Path = ROOT, run=subprocess.run) -> dict:
    """Aktivieren legt die Aufgabe beim ersten Mal an; Deaktivieren schaltet eine vorhandene nur ab."""
    if not supported():
        raise AutostartError("nur unter Windows")
    cur = status(name, run)
    if enabled:
        if not cur["exists"]:
            _ps(create_script(name, root), run)
        else:
            _ps(f"Enable-ScheduledTask -TaskName {_q(name)} | Out-Null", run)
    elif cur["exists"]:
        _ps(f"Disable-ScheduledTask -TaskName {_q(name)} | Out-Null", run)
    return status(name, run)

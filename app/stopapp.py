"""Stop Reat TV completely, by PID rather than by asking it to shut down.

Neither Task Scheduler's "End" nor Ctrl+C in a console reliably bring down the whole process
tree here: both only reach the top process (the task's powershell.exe, or the console's foreground
process), and the uvicorn/gateway/ffmpeg descendants can be left running as orphans once that
top process is gone (observed: dead parent PID, port still answering). Killing every process in
the tree directly, by PID, works regardless of what started it or whether it cooperates.
"""
from __future__ import annotations

import threading
import time


def _listening_pids(psutil_mod, ports: set[int]) -> set[int]:
    pids = set()
    for c in psutil_mod.net_connections(kind="tcp"):
        if c.status == psutil_mod.CONN_LISTEN and c.laddr and c.laddr.port in ports and c.pid:
            pids.add(c.pid)
    return pids


def _kill_tree(psutil_mod, pid: int) -> None:
    try:
        proc = psutil_mod.Process(pid)
        family = [proc, *proc.children(recursive=True)]
    except psutil_mod.Error:
        return
    for p in family:
        try:
            p.kill()
        except psutil_mod.Error:
            pass
    psutil_mod.wait_procs(family, timeout=5)


def stop_now(*ports: int, delay: float = 0.4, sleep=time.sleep, psutil_mod=None) -> threading.Thread:
    """Kill every process tree listening on `ports`, after `delay` s.

    The delay lets this call's own HTTP response leave first - it is served by one of those
    processes. Which PIDs to kill is decided now, before the delay, while they're still listed.
    Returns the background thread doing the killing (tests can join it; callers can ignore it)."""
    if psutil_mod is None:
        import psutil as psutil_mod
    pids = _listening_pids(psutil_mod, set(ports))

    def _go():
        sleep(delay)
        for pid in pids:
            _kill_tree(psutil_mod, pid)

    t = threading.Thread(target=_go, daemon=True)
    t.start()
    return t

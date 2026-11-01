"""Kindprozesse enden mit dem Elternprozess (Windows-Job-Objekt)."""
import subprocess
import sys
import textwrap

import pytest


@pytest.mark.skipif(sys.platform != "win32", reason="nur Windows")
def test_a_child_dies_when_its_parent_is_killed_hard():
    # Ein Elternprozess legt sich ins Job-Objekt, startet ein Kind (schläft) und wird dann hart beendet.
    parent = textwrap.dedent("""
        import subprocess, sys, time
        sys.path.insert(0, r"%s")
        from app import winjob
        assert winjob.kill_children_on_exit()
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        print(child.pid, flush=True)
        time.sleep(120)
    """ % __import__("pathlib").Path(__file__).resolve().parent.parent)
    p = subprocess.Popen([sys.executable, "-c", parent], stdout=subprocess.PIPE, text=True)
    child_pid = int(p.stdout.readline())
    p.kill()
    p.wait(10)
    import time
    for _ in range(50):
        if not alive(child_pid):
            return
        time.sleep(0.1)
    subprocess.run(["taskkill", "/F", "/PID", str(child_pid)], capture_output=True)
    pytest.fail("das Kind lebt nach dem Ende des Elternprozesses noch")


def alive(pid: int) -> bool:
    import ctypes
    k32 = ctypes.WinDLL("kernel32")
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    h = k32.OpenProcess(0x1000, 0, pid)                  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False                                      # gibt es nicht mehr
    code = ctypes.c_uint32()
    k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    k32.GetExitCodeProcess(h, ctypes.byref(code))
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle(h)
    return code.value == 259                              # STILL_ACTIVE

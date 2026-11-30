"""Start and close the real Windows app on a private desktop."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import tempfile
import time
import uuid
from ctypes import wintypes as win
from pathlib import Path


class StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", win.DWORD), ("reserved", win.LPWSTR), ("desktop", win.LPWSTR),
        ("title", win.LPWSTR), ("x", win.DWORD), ("y", win.DWORD),
        ("width", win.DWORD), ("height", win.DWORD), ("columns", win.DWORD),
        ("rows", win.DWORD), ("fill", win.DWORD), ("flags", win.DWORD),
        ("show", win.WORD), ("reserved_size", win.WORD), ("reserved_data", ctypes.c_void_p),
        ("stdin", win.HANDLE), ("stdout", win.HANDLE), ("stderr", win.HANDLE),
    ]


class ProcessInfo(ctypes.Structure):
    _fields_ = [
        ("process", win.HANDLE), ("thread", win.HANDLE),
        ("pid", win.DWORD), ("tid", win.DWORD),
    ]


WindowCallback = ctypes.WINFUNCTYPE(win.BOOL, win.HWND, win.LPARAM)
user = ctypes.WinDLL("user32", use_last_error=True)
kernel = ctypes.WinDLL("kernel32", use_last_error=True)
user.CreateDesktopW.argtypes = [win.LPCWSTR, win.LPCWSTR, ctypes.c_void_p, win.DWORD, win.DWORD, ctypes.c_void_p]
user.CreateDesktopW.restype = win.HANDLE
user.CloseDesktop.argtypes = [win.HANDLE]
user.EnumDesktopWindows.argtypes = [win.HANDLE, WindowCallback, win.LPARAM]
user.IsWindowVisible.argtypes = [win.HWND]
user.IsHungAppWindow.argtypes = [win.HWND]
user.GetWindowTextW.argtypes = [win.HWND, win.LPWSTR, ctypes.c_int]
user.GetClassNameW.argtypes = [win.HWND, win.LPWSTR, ctypes.c_int]
user.PostMessageW.argtypes = [win.HWND, win.UINT, win.WPARAM, win.LPARAM]
kernel.CreateProcessW.argtypes = [
    win.LPCWSTR, win.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, win.BOOL,
    win.DWORD, ctypes.c_void_p, win.LPCWSTR, ctypes.POINTER(StartupInfo), ctypes.POINTER(ProcessInfo),
]
kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, win.LPCWSTR]
kernel.CreateJobObjectW.restype = win.HANDLE
kernel.AssignProcessToJobObject.argtypes = [win.HANDLE, win.HANDLE]
kernel.TerminateJobObject.argtypes = [win.HANDLE, win.UINT]
kernel.TerminateProcess.argtypes = [win.HANDLE, win.UINT]
kernel.ResumeThread.argtypes = [win.HANDLE]
kernel.ResumeThread.restype = win.DWORD
kernel.WaitForSingleObject.argtypes = [win.HANDLE, win.DWORD]
kernel.WaitForSingleObject.restype = win.DWORD
kernel.GetExitCodeProcess.argtypes = [win.HANDLE, ctypes.POINTER(win.DWORD)]
kernel.CloseHandle.argtypes = [win.HANDLE]


def require(result: object) -> None:
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())


def wait_for_main_window(desktop: int, process: int, version: str) -> tuple[int, str]:
    windows: list[tuple[int, str, str]] = []

    @WindowCallback
    def collect(hwnd: int, _data: int) -> bool:
        if user.IsWindowVisible(hwnd):
            title = ctypes.create_unicode_buffer(256)
            name = ctypes.create_unicode_buffer(256)
            user.GetWindowTextW(hwnd, title, len(title))
            user.GetClassNameW(hwnd, name, len(name))
            if name.value in ("TkTopLevel", "#32770"):
                windows.append((hwnd, title.value, name.value))
        return True

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if kernel.WaitForSingleObject(process, 50) == 0:
            raise RuntimeError("Packaged application exited before opening its main window.")
        windows.clear()
        # EnumDesktopWindows also sees the Tk window from the one-file bootloader's child.
        user.EnumDesktopWindows(desktop, collect, 0)
        if len(windows) > 1 or any(name == "#32770" or title.lower() == "tk" for _, title, name in windows):
            raise RuntimeError(f"Unexpected visible startup windows: {windows}")
        if windows:
            hwnd, title, _ = windows[0]
            if title.endswith(f"v{version}") and not user.IsHungAppWindow(hwnd):
                return hwnd, title
    raise RuntimeError("No responsive main window appeared within 30 seconds.")


def verify(exe: Path, version: str, profile: str) -> None:
    desktop_name = f"DropsBuild-{uuid.uuid4().hex}"
    desktop = user.CreateDesktopW(desktop_name, None, None, 0, 0x01FF, None)
    require(desktop)
    process = ProcessInfo()
    job = None
    assigned = False
    try:
        job = kernel.CreateJobObjectW(None, None)
        require(job)
        environment = dict(os.environ)
        environment["USERPROFILE"] = profile
        environment.pop("OVERWATCH_UPDATE_READY", None)
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            environment[key] = "http://127.0.0.1:1"
        environment["NO_PROXY"] = ""
        block = ctypes.create_unicode_buffer("\0".join(f"{k}={environment[k]}" for k in sorted(environment)) + "\0")
        startup = StartupInfo(cb=ctypes.sizeof(StartupInfo), desktop=desktop_name)
        command = ctypes.create_unicode_buffer(subprocess.list2cmdline([str(exe)]))
        flags = 0x00000004 | 0x00000400  # CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT
        require(kernel.CreateProcessW(str(exe), command, None, None, False, flags, block,
                                      str(exe.parent), ctypes.byref(startup), ctypes.byref(process)))
        # Enroll the bootloader before it can start a child, so failure cleanup owns both.
        assigned = bool(kernel.AssignProcessToJobObject(job, process.process))
        require(assigned)
        if kernel.ResumeThread(process.thread) == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        hwnd, title = wait_for_main_window(desktop, process.process, version)
        require(user.PostMessageW(hwnd, 0x0010, 0, 0))  # WM_CLOSE
        exit_code = win.DWORD()
        if kernel.WaitForSingleObject(process.process, 10000) != 0:
            raise RuntimeError("Packaged application did not exit after closing its window.")
        require(kernel.GetExitCodeProcess(process.process, ctypes.byref(exit_code)))
        if exit_code.value or (Path(profile) / "AppData/Roaming/OverwatchBiliDrops/crash.log").exists():
            raise RuntimeError(f"Packaged application failed during startup or exit ({exit_code.value}).")
        print(f"Packaged GUI smoke test OK: {title}")
    finally:
        if process.process:
            if assigned:
                kernel.TerminateJobObject(job, 1)
            elif kernel.WaitForSingleObject(process.process, 0) != 0:
                kernel.TerminateProcess(process.process, 1)
            kernel.WaitForSingleObject(process.process, 5000)
            kernel.CloseHandle(process.thread)
            kernel.CloseHandle(process.process)
        if job:
            kernel.CloseHandle(job)
        user.CloseDesktop(desktop)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="drops-build-gui-") as profile:
        verify(Path(sys.argv[1]).resolve(strict=True), sys.argv[2], profile)

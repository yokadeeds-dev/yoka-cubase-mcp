"""
Windows-side helpers for what the MIDI Remote API cannot do: launching Cubase
with a project file, and answering Cubase's dialogs through window messages
(standard Win32 controls only; nothing is clicked by screen position).

Observed on Cubase 14/15 (Chinese UI):
- folder / file pickers are standard #32770 dialogs (Edit + Button controls);
- Steinberg message boxes (sample rate, Discard/Keep ...) carry real Win32
  Button children with their captions;
- the Add Track dialog is fully custom-drawn: Enter confirms its defaults;
- track renaming opens a transient in-place Edit inside the project window.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import time
import winreg
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import win32con
import win32gui
import win32process

user32 = ctypes.windll.user32

MAIN_WINDOW_MARKERS = (" - ",)  # "Cubase Pro 工程 - X", "MixConsole - X"
PROJECT_WINDOW_WORDS = ("工程 - ", "Project - ")
MIXCONSOLE_PREFIX = "MixConsole"


@dataclass
class Dialog:
    hwnd: int
    title: str
    cls: str
    buttons: dict[str, int] = field(default_factory=dict)  # caption -> hwnd
    edits: list[int] = field(default_factory=list)

    @property
    def standard(self) -> bool:
        return self.cls == "#32770"

    def describe(self) -> dict:
        return {"hwnd": self.hwnd, "title": self.title, "standard": self.standard, "buttons": list(self.buttons)}


def cubase_pids() -> set[int]:
    out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, errors="replace").stdout
    pids = set()
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) > 1 and parts[0].lower().startswith("cubase") and parts[0].lower().endswith(".exe"):
            pids.add(int(parts[1]))
    return pids


def cubase_executable() -> str:
    """Cubase executable registered for .cpr files (falls back to the running process)."""
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, ".cpr") as k:
            prog = winreg.QueryValue(k, None)
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"{prog}\shell\open\command") as k:
            cmd = winreg.QueryValue(k, None)
        exe = cmd.split('"')[1] if cmd.startswith('"') else cmd.split()[0]
        if Path(exe).is_file():
            return exe
    except OSError:
        pass
    for candidate in (r"C:\Program Files\Steinberg\Cubase 15\Cubase15.exe", r"C:\Program Files\Steinberg\Cubase 14\Cubase14.exe"):
        if Path(candidate).is_file():
            return candidate
    raise FileNotFoundError("Cubase executable not found (no .cpr association)")


def _get_text(hwnd: int) -> str:
    n = user32.SendMessageW(hwnd, win32con.WM_GETTEXTLENGTH, 0, 0)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.SendMessageW(hwnd, win32con.WM_GETTEXT, n + 1, buf)
    return buf.value


def top_windows() -> list[tuple[int, str, str]]:
    pids = cubase_pids()
    found: list[tuple[int, str, str]] = []

    def cb(h, _):
        if win32gui.IsWindowVisible(h) and win32process.GetWindowThreadProcessId(h)[1] in pids:
            title = win32gui.GetWindowText(h)
            if title:
                found.append((h, title, win32gui.GetClassName(h)))
        return True

    win32gui.EnumWindows(cb, None)
    return found


def project_windows() -> list[str]:
    """Names of the projects whose main window is open."""
    names = []
    for _, title, _ in top_windows():
        for word in PROJECT_WINDOW_WORDS:
            if word in title:
                names.append(title.split(word, 1)[1].strip())
    return names


def _children(hwnd: int) -> list[int]:
    kids: list[int] = []

    def cb(c, _):
        kids.append(c)
        return True

    try:
        win32gui.EnumChildWindows(hwnd, cb, None)
    except win32gui.error:
        pass
    return kids


def dialogs() -> list[Dialog]:
    """Cubase windows that are neither project windows nor the MixConsole."""
    out = []
    for h, title, cls in top_windows():
        if any(w in title for w in PROJECT_WINDOW_WORDS) or title.startswith(MIXCONSOLE_PREFIX):
            continue
        if title in ("Cubase Pro Hub", "Cubase Hub") or win32gui.GetWindowRect(h)[2] - win32gui.GetWindowRect(h)[0] < 60:
            continue
        d = Dialog(hwnd=h, title=title, cls=cls)
        for c in _children(h):
            if not win32gui.IsWindowVisible(c):
                continue
            ccls = win32gui.GetClassName(c)
            if ccls == "Button":
                caption = win32gui.GetWindowText(c).replace("&", "")
                if caption:
                    d.buttons[caption] = c
            elif ccls == "Edit":
                d.edits.append(c)
        out.append(d)
    return out


def wait_for(predicate: Callable[[], object], timeout: float, poll: float = 0.2) -> object:
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() > deadline:
            return value
        time.sleep(poll)


def click(button_hwnd: int) -> None:
    user32.SendMessageW(button_hwnd, win32con.BM_CLICK, 0, 0)


def press(hwnd: int, vk: int) -> None:
    user32.PostMessageW(hwnd, win32con.WM_KEYDOWN, vk, 0x00000001)
    user32.PostMessageW(hwnd, win32con.WM_KEYUP, vk, 0xC0000001)


def set_text(edit_hwnd: int, text: str) -> str:
    user32.SendMessageW(edit_hwnd, win32con.WM_SETTEXT, 0, ctypes.c_wchar_p(text))
    return _get_text(edit_hwnd)


def find_button(d: Dialog, *captions: str) -> int | None:
    for want in captions:
        for caption, hwnd in d.buttons.items():
            if caption.strip().casefold() == want.casefold():
                return hwnd
    return None


# --------------------------------------------------------------- pickers --

SELECT_FOLDER = ("选择文件夹", "Select Folder")
SAMPLE_RATE_ADJUST = ("调整工程设置", "Adjust Project Settings")
SAMPLE_RATE_KEEP = ("允许不同采样率", "Allow Different Sample Rate")


def answer_folder_picker(d: Dialog, folder: str) -> bool:
    edit = next((e for e in d.edits if win32gui.GetDlgCtrlID(e) == 1152), d.edits[0] if d.edits else None)
    button = find_button(d, *SELECT_FOLDER)
    if edit is None or button is None:
        return False
    set_text(edit, folder)
    click(button)
    return True


def in_place_edit(project_hwnd: int | None = None) -> int | None:
    """The transient Edit Cubase shows while renaming (inside a project window)."""
    for h, title, _ in top_windows():
        if project_hwnd is not None and h != project_hwnd:
            continue
        if not any(w in title for w in PROJECT_WINDOW_WORDS):
            continue
        for c in _children(h):
            if win32gui.GetClassName(c) == "Edit" and win32gui.IsWindowVisible(c):
                return c
    return None


def close_window(hwnd: int) -> None:
    win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)


def launch_with(path: str) -> None:
    subprocess.Popen([cubase_executable(), os.path.abspath(path)], close_fds=True)

"""Pure-stdlib Antigravity Chat Composer `/compact` Dispatcher.

Empirically in Google Antigravity App, backend & sidecar programmatic message APIs
(`agentapi send-message`, `agentapi send-message --as-user`, and
`window.sidecar.agent.sendMessage`) deliver `/compact` as a `<SYSTEM_MESSAGE>` or
plain prompt rather than invoking the interactive `/compact` slash-command handler
(`CHECKPOINT` compaction).

When the user explicitly clicks the **Manual Compress** button inside Antigravity's
UI, this module safely verifies that Antigravity is the active foreground window
and triggers Antigravity's own documented keyboard workflow:
  1. Focus the message box (`Ctrl+L` on Windows/Linux, `Cmd+L` on macOS)
  2. Type `/compact` (no trailing space) via `KEYEVENTF_UNICODE` so CJK IMEs never
     garble it, user clipboard is never touched, and Antigravity's `/` slash-command
     autocomplete menu opens with `/compact` highlighted
  3. Press `Enter` (accepts `/compact` slash-command pill) -> pause -> press `Enter`
     (submits native `/compact` compaction; harmless no-op if already submitted).

Zero external dependencies (Python 3.12 stdlib `ctypes` / `subprocess` only).
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from typing import Any


def is_antigravity_window(exe_path: str, title: str) -> bool:
    """Strict safety predicate so keystrokes are NEVER sent to any non-Antigravity app."""
    exe_l = (exe_path or "").strip().lower()
    title_l = (title or "").strip().lower()
    if "antigravity" in exe_l or "antigravity" in title_l:
        return True
    return False


# ------------------------------------------------------------------
# Windows Pure-Stdlib Win32 Implementation (`ctypes`)
# ------------------------------------------------------------------

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", _ULONG_PTR),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", _ULONG_PTR),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [
            ("mi", _MOUSEINPUT),
            ("ki", _KEYBDINPUT),
            ("hi", _HARDWAREINPUT),
        ]

    class _INPUT(ctypes.Structure):
        _fields_ = [
            ("type", wintypes.DWORD),
            ("u", _INPUT_UNION),
        ]

    _INPUT_KEYBOARD = 1
    _KEYEVENTF_KEYUP = 0x0002
    _KEYEVENTF_UNICODE = 0x0004

    _VK_LBUTTON = 0x01
    _VK_RETURN = 0x0D
    _VK_SHIFT = 0x10
    _VK_CONTROL = 0x11
    _VK_MENU = 0x12
    _VK_L = 0x4C
    _VK_V = 0x56

    _CF_UNICODETEXT = 13
    _GMEM_MOVEABLE = 0x0002
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    # Explicit 64-bit-safe argtypes / restype bindings
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    _user32.GetAsyncKeyState.restype = ctypes.c_short
    _user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    _user32.SendInput.restype = wintypes.UINT

    _user32.OpenClipboard.argtypes = [wintypes.HWND]
    _user32.OpenClipboard.restype = wintypes.BOOL
    _user32.CloseClipboard.argtypes = []
    _user32.CloseClipboard.restype = wintypes.BOOL
    _user32.EmptyClipboard.argtypes = []
    _user32.EmptyClipboard.restype = wintypes.BOOL
    _user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    _user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    _user32.CountClipboardFormats.argtypes = []
    _user32.CountClipboardFormats.restype = ctypes.c_int
    _user32.GetClipboardData.argtypes = [wintypes.UINT]
    _user32.GetClipboardData.restype = ctypes.c_void_p
    _user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    _user32.SetClipboardData.restype = ctypes.c_void_p

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _kernel32.GlobalAlloc.restype = ctypes.c_void_p
    _kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalLock.restype = ctypes.c_void_p
    _kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalUnlock.restype = wintypes.BOOL
    _kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalFree.restype = ctypes.c_void_p

    def _win32_foreground_info() -> tuple[str, str]:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return "", ""
        tlen = _user32.GetWindowTextLengthW(hwnd)
        title = ""
        if tlen > 0:
            tbuf = ctypes.create_unicode_buffer(tlen + 2)
            _user32.GetWindowTextW(hwnd, tbuf, tlen + 2)
            title = tbuf.value

        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe_path = ""
        if pid.value:
            hproc = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
            if hproc:
                try:
                    ebuf = ctypes.create_unicode_buffer(1024)
                    elen = wintypes.DWORD(1024)
                    if _kernel32.QueryFullProcessImageNameW(hproc, 0, ebuf, ctypes.byref(elen)):
                        exe_path = ebuf.value
                finally:
                    _kernel32.CloseHandle(hproc)
        return exe_path, title

    def _win32_wait_keys_released(timeout_sec: float = 0.35) -> None:
        deadline = time.monotonic() + timeout_sec
        watched = (_VK_LBUTTON, _VK_CONTROL, _VK_SHIFT, _VK_MENU)
        while time.monotonic() < deadline:
            if not any(_user32.GetAsyncKeyState(vk) & 0x8000 for vk in watched):
                return
            time.sleep(0.015)

    def _win32_send_inputs(items: list[_INPUT]) -> int:
        if not items:
            return 0
        arr = (_INPUT * len(items))(*items)
        return int(_user32.SendInput(len(items), arr, ctypes.sizeof(_INPUT)))

    def _win32_vk(vk: int, keyup: bool = False) -> _INPUT:
        inp = _INPUT()
        inp.type = _INPUT_KEYBOARD
        inp.u.ki.wVk = vk
        inp.u.ki.wScan = 0
        inp.u.ki.dwFlags = _KEYEVENTF_KEYUP if keyup else 0
        return inp

    def _win32_send_combo(mod_vk: int, key_vk: int) -> bool:
        seq = [
            _win32_vk(mod_vk, False),
            _win32_vk(key_vk, False),
            _win32_vk(key_vk, True),
            _win32_vk(mod_vk, True),
        ]
        return _win32_send_inputs(seq) == len(seq)

    def _win32_send_key(vk: int) -> bool:
        seq = [_win32_vk(vk, False), _win32_vk(vk, True)]
        return _win32_send_inputs(seq) == len(seq)

    def _win32_send_unicode_text(text: str) -> bool:
        for ch in text:
            code = ord(ch)
            down = _INPUT()
            down.type = _INPUT_KEYBOARD
            down.u.ki.wVk = 0
            down.u.ki.wScan = code
            down.u.ki.dwFlags = _KEYEVENTF_UNICODE

            up = _INPUT()
            up.type = _INPUT_KEYBOARD
            up.u.ki.wVk = 0
            up.u.ki.wScan = code
            up.u.ki.dwFlags = _KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP

            if _win32_send_inputs([down, up]) != 2:
                return False
            time.sleep(0.015)
        return True

    def _win32_open_clipboard(retries: int = 8) -> bool:
        for _ in range(retries):
            if _user32.OpenClipboard(None):
                return True
            time.sleep(0.015)
        return False

    def _win32_try_read_text_clipboard() -> tuple[bool, str | None]:
        """Return (can_safely_use_clipboard, previous_text_or_None).

        If clipboard currently holds non-text data (e.g. a screenshot image), returns
        (False, None) so we fall back to `KEYEVENTF_UNICODE` without destroying it!
        """
        if not _win32_open_clipboard():
            return False, None
        try:
            has_text = bool(_user32.IsClipboardFormatAvailable(_CF_UNICODETEXT))
            fmt_cnt = int(_user32.CountClipboardFormats())
            if fmt_cnt > 0 and not has_text:
                return False, None
            if not has_text:
                return True, None
            hdata = _user32.GetClipboardData(_CF_UNICODETEXT)
            if not hdata:
                return True, None
            ptr = _kernel32.GlobalLock(hdata)
            if not ptr:
                return True, None
            try:
                prev = ctypes.wstring_at(ptr)
            finally:
                _kernel32.GlobalUnlock(hdata)
            return True, prev
        finally:
            _user32.CloseClipboard()

    def _win32_set_text_clipboard(text: str | None) -> bool:
        if not _win32_open_clipboard():
            return False
        try:
            _user32.EmptyClipboard()
            if text is None:
                return True
            raw = (text + "\0").encode("utf-16-le")
            hmem = _kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(raw))
            if not hmem:
                return False
            ptr = _kernel32.GlobalLock(hmem)
            if not ptr:
                _kernel32.GlobalFree(hmem)
                return False
            try:
                ctypes.memmove(ptr, raw, len(raw))
            finally:
                _kernel32.GlobalUnlock(hmem)
            if not _user32.SetClipboardData(_CF_UNICODETEXT, hmem):
                _kernel32.GlobalFree(hmem)
                return False
            return True
        finally:
            _user32.CloseClipboard()

    def _dispatch_windows(command_text: str) -> dict[str, Any]:
        exe_path, title = _win32_foreground_info()
        if not is_antigravity_window(exe_path, title):
            return {
                "dispatched": False,
                "method": "win32_composer",
                "reason": "前台窗口不是 Antigravity，已取消自动键入以防误触",
            }

        time.sleep(0.055)
        _win32_wait_keys_released(timeout_sec=0.35)

        # Re-verify foreground right before sending keys
        exe2, title2 = _win32_foreground_info()
        if not is_antigravity_window(exe2, title2):
            return {
                "dispatched": False,
                "method": "win32_composer",
                "reason": "焦点已离开 Antigravity 窗口",
            }

        # Step 1: Focus Antigravity message box (`Ctrl + L`)
        if not _win32_send_combo(_VK_CONTROL, _VK_L):
            return {
                "dispatched": False,
                "method": "win32_composer",
                "reason": "发送 Ctrl+L 失败",
            }
        time.sleep(0.16)

        # Step 2: Type `/compact` char-by-char via `KEYEVENTF_UNICODE` (immune to CJK IME,
        # never touches clipboard, and triggers Antigravity's `/` slash-command popup menu!)
        ok_insert = _win32_send_unicode_text(command_text)
        if not ok_insert:
            return {
                "dispatched": False,
                "method": "win32_composer_slash",
                "reason": "键入 /compact 指令失败",
            }

        # Step 3: Wait for slash-command menu to filter to `/compact`, press Enter #1 to
        # convert into the native `/compact` slash-command pill, then Enter #2 to submit!
        time.sleep(0.28)
        if not _win32_send_key(_VK_RETURN):
            return {
                "dispatched": False,
                "method": "win32_composer_slash",
                "reason": "确认 /compact 斜杠命令失败",
            }
        time.sleep(0.24)
        if not _win32_send_key(_VK_RETURN):
            return {
                "dispatched": False,
                "method": "win32_composer_slash",
                "reason": "提交 /compact 指令失败",
            }
        return {
            "dispatched": True,
            "method": "win32_composer_slash",
            "command": command_text,
        }


def _dispatch_macos(command_text: str) -> dict[str, Any]:
    script = (
        'tell application "System Events"\n'
        '  set frontApp to name of first application process whose frontmost is true\n'
        '  if frontApp does not contain "Antigravity" then\n'
        '    return "NOT_ANTIGRAVITY"\n'
        '  end if\n'
        '  keystroke "l" using {command down}\n'
        '  delay 0.16\n'
        f'  keystroke "{command_text}"\n'
        '  delay 0.28\n'
        '  key code 36\n'
        '  delay 0.24\n'
        '  key code 36\n'
        '  return "OK"\n'
        'end tell\n'
    )
    try:
        res = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        out = (res.stdout or "").strip()
        if res.returncode == 0 and out == "OK":
            return {"dispatched": True, "method": "macos_osascript", "command": command_text}
        if out == "NOT_ANTIGRAVITY":
            return {"dispatched": False, "method": "macos_osascript", "reason": "前台窗口不是 Antigravity"}
        return {"dispatched": False, "method": "macos_osascript", "reason": (res.stderr or out or "osascript error")[:120]}
    except Exception as exc:
        return {"dispatched": False, "method": "macos_osascript", "reason": str(exc)[:120]}


def dispatch_composer_compact(command_text: str = "/compact") -> dict[str, Any]:
    """Dispatch `/compact` into Antigravity's active chat composer via its slash-command menu.

    Types bare `"/compact"` (without trailing space) via `KEYEVENTF_UNICODE`, waits for the
    slash-command autocomplete menu to highlight `/compact`, presses `Enter` once to convert
    it into Antigravity's structured `/compact` command pill, and presses `Enter` a second
    time to submit real `CHECKPOINT` compaction.
    """
    if os.environ.get("BILLION_CONTEXT_NO_GUI_SEND") == "1":
        return {"dispatched": False, "method": "disabled_env", "reason": "测试/无头环境已禁用自动键入"}

    cmd = str(command_text or "/compact").strip() or "/compact"

    if sys.platform == "win32":
        try:
            return _dispatch_windows(cmd)
        except Exception as exc:
            return {"dispatched": False, "method": "win32_composer_slash", "reason": str(exc)[:120]}
    if sys.platform == "darwin":
        return _dispatch_macos(cmd)
    return {"dispatched": False, "method": "unsupported_os", "reason": f"当前系统 ({sys.platform}) 请手动粘贴发送 /compact"}

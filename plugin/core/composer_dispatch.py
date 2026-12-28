"""Pure-stdlib Antigravity Chat Composer `/compact` Dispatcher.

Empirically in Google Antigravity App, backend & sidecar programmatic message APIs
(`agentapi send-message`, `agentapi send-message --as-user`, and
`window.sidecar.agent.sendMessage`) deliver `/compact` as a `<SYSTEM_MESSAGE>` or
plain prompt rather than invoking the interactive `/compact` slash-command handler
(`CHECKPOINT` compaction).

In Antigravity IDE (`extensions/agy/package.json`), `Ctrl+L` (`Cmd+L` on macOS) is
bound to `antigravity.toggleChatFocus` which **CLOSES/COLLAPSES** the entire Agent
chat sidebar whenever `antigravity.chatFocused` is already true!

To avoid EVER toggling or collapsing the chat panel, this module uses **Windows UI
Automation (`UIAutomationClient`)** to:
  1. Verify Antigravity is the active foreground window (and optionally user idle)
  2. Locate the visible `Message input` composer element inside the Agent panel
     (aborting cleanly if the sidebar is collapsed/hidden, so sidebar state never changes!)
  3. Verify the composer has no unsent user draft (`ValuePattern`)
  4. Focus `Message input` directly via `AutomationElement.SetFocus()` (**ZERO `Ctrl+L`!**)
  5. Type `/compact` via `KEYEVENTF_UNICODE` -> `Enter` -> `Enter` to trigger native
     `CHECKPOINT` compaction while leaving the chat sidebar untouched.

Zero external dependencies (Python 3.12 stdlib `ctypes` / `subprocess` only).
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_LAST_GOOD_HWND: int = 0
_COMPOSER_NAME_CANDIDATES = (
    "Message input",
    "消息输入",
    "输入消息",
    "Type a message",
    "Ask anything",
    "输入指令",
)
_AGENT_CONTAINER_CANDIDATES = (
    "Agent",
    "智能体",
    "Chat",
    "对话",
)


def count_transcript_checkpoints(transcript_path: str | Path | None) -> int:
    """Count `CHECKPOINT` entries in a conversation transcript.jsonl (fast bounded tail/scan)."""
    if not transcript_path:
        return 0
    p = Path(transcript_path)
    if not p.is_file():
        return 0
    count = 0
    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if "CHECKPOINT" not in line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict) and str(obj.get("type") or "").upper() == "CHECKPOINT":
                    count += 1
    except OSError:
        return 0
    return count


def verify_compact_checkpoint(
    transcript_path: str | Path | None,
    before_count: int,
    *,
    wait_sec: float = 4.5,
    poll_sec: float = 0.4,
) -> dict[str, Any]:
    """Poll transcript.jsonl briefly after dispatching `/compact` to confirm a new CHECKPOINT appeared."""
    if not transcript_path or not Path(transcript_path).is_file():
        return {"verified": False, "before": before_count, "after": before_count, "reason": "no_transcript"}
    deadline = time.monotonic() + max(0.0, float(wait_sec))
    after = before_count
    while True:
        after = count_transcript_checkpoints(transcript_path)
        if after > before_count:
            return {"verified": True, "before": before_count, "after": after}
        if time.monotonic() >= deadline:
            break
        time.sleep(max(0.1, float(poll_sec)))
    return {"verified": False, "before": before_count, "after": after, "reason": "checkpoint_not_observed"}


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

    class _LASTINPUTINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("dwTime", wintypes.DWORD),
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
    _user32.GetLastInputInfo.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
    _user32.GetLastInputInfo.restype = wintypes.BOOL
    _kernel32.GetTickCount.argtypes = []
    _kernel32.GetTickCount.restype = wintypes.DWORD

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

    def _win32_last_input_idle_sec() -> float:
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not _user32.GetLastInputInfo(ctypes.byref(lii)):
            return 0.0
        now_tick = int(_kernel32.GetTickCount())
        elapsed_ms = (now_tick - int(lii.dwTime)) & 0xFFFFFFFF
        return elapsed_ms / 1000.0

    def _win32_foreground_hwnd_info() -> tuple[int, str, str]:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return 0, "", ""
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
        return int(hwnd), exe_path, title

    def _win32_foreground_info() -> tuple[str, str]:
        _, exe_path, title = _win32_foreground_hwnd_info()
        return exe_path, title

    def _win32_uia_focus_composer(hwnd: int, *, focus: bool = True) -> dict[str, Any]:
        """Locate and optionally focus Antigravity's composer via Windows UIA without EVER sending Ctrl+L.

        Supports English and Chinese composer names (`Message input`, `消息输入`, `Ask anything`, etc.)
        and falls back to visible focusable ComboBox/Edit elements inside the Agent/Chat container.
        Checks:
          1. Composer exists and is visible (`!IsOffscreen`, `IsEnabled`, `Width>=40`, `Height>=15`)
             — if collapsed/hidden, aborts so the sidebar state is NEVER altered.
          2. `ValuePattern.Current.Value` is empty — never overwrites an unsent user draft (when focusing).
          3. If not already focused (`!HasKeyboardFocus`), calls `AutomationElement.SetFocus()` directly
             and verifies `HasKeyboardFocus` becomes `True` (zero `Ctrl+L` toggle risk).
        """
        global _LAST_GOOD_HWND
        if not hwnd:
            return {"ok": False, "reason": "无效的前台窗口句柄"}
        name_ps = ",".join(f"'{n}'" for n in _COMPOSER_NAME_CANDIDATES)
        cont_ps = ",".join(f"'{c}'" for c in _AGENT_CONTAINER_CANDIDATES)
        focus_flag = "$true" if focus else "$false"
        ps_script = (
            "Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes\n"
            f"$root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]{int(hwnd)})\n"
            "if (-not $root) { Write-Output 'ERR|NO_ROOT'; exit 0 }\n"
            f"$names = @({name_ps})\n"
            f"$containers = @({cont_ps})\n"
            "$cCombo = [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::ComboBox)\n"
            "$cEdit = [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Edit)\n"
            "$cInput = [System.Windows.Automation.OrCondition]::new(@($cCombo, $cEdit))\n"
            "$el = $null\n"
            "$matchedName = ''\n"
            "foreach ($nm in $names) {\n"
            "  $cName = [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::NameProperty, $nm)\n"
            "  $cond = [System.Windows.Automation.AndCondition]::new(@($cName, $cInput))\n"
            "  $cand = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $cond)\n"
            "  if ($cand) { $el = $cand; $matchedName = $nm; break }\n"
            "}\n"
            "if (-not $el) {\n"
            "  foreach ($cn in $containers) {\n"
            "    $cAgent = [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::NameProperty, $cn)\n"
            "    $agentDoc = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $cAgent)\n"
            "    if ($agentDoc) {\n"
            "      $cands = $agentDoc.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cInput)\n"
            "      for ($i = $cands.Count - 1; $i -ge 0; $i--) {\n"
            "        $cand = $cands[$i]\n"
            "        $cc = $cand.Current\n"
            "        if (-not $cc.IsOffscreen -and $cc.IsEnabled -and $cc.IsKeyboardFocusable -and $cc.BoundingRectangle.Width -ge 100 -and $cc.BoundingRectangle.Height -ge 18) { $el = $cand; $matchedName = [string]$cc.Name; break }\n"
            "      }\n"
            "      if ($el) { break }\n"
            "    }\n"
            "  }\n"
            "}\n"
            "if (-not $el) { Write-Output 'ERR|NO_COMPOSER'; exit 0 }\n"
            "$cur = $el.Current\n"
            "$rect = $cur.BoundingRectangle\n"
            "if ($cur.IsOffscreen -or (-not $cur.IsEnabled) -or $rect.Width -lt 40 -or $rect.Height -lt 15) {\n"
            "  Write-Output 'ERR|HIDDEN'; exit 0\n"
            "}\n"
            f"if (-not {focus_flag}) {{ Write-Output ('OK|FOUND|' + $matchedName); exit 0 }}\n"
            "$vp = $null\n"
            "if ($el.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {\n"
            "  $val = [string]$vp.Current.Value\n"
            "  if ($val.Trim().Length -gt 0) { Write-Output 'ERR|DRAFT_PRESENT'; exit 0 }\n"
            "}\n"
            "if ($cur.HasKeyboardFocus) { Write-Output ('OK|ALREADY_FOCUSED|' + $matchedName); exit 0 }\n"
            "$el.SetFocus()\n"
            "Start-Sleep -Milliseconds 70\n"
            "if ($el.Current.HasKeyboardFocus) { Write-Output ('OK|UIA_SET_FOCUS|' + $matchedName); exit 0 }\n"
            "$foc = [System.Windows.Automation.AutomationElement]::FocusedElement\n"
            "if ($foc -and ($names -contains [string]$foc.Current.Name)) { Write-Output ('OK|UIA_SET_FOCUS|' + [string]$foc.Current.Name); exit 0 }\n"
            "Write-Output 'ERR|FOCUS_FAILED'\n"
        )
        enc = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=6,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception as exc:
            return {"ok": False, "reason": f"UIA 检测失败: {str(exc)[:100]}"}
        out_lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
        status_line = out_lines[-1] if out_lines else ""
        if status_line.startswith("OK|ALREADY_FOCUSED"):
            _LAST_GOOD_HWND = int(hwnd)
            matched = status_line.split("|", 2)[2] if status_line.count("|") >= 2 else ""
            return {"ok": True, "focus_method": "uia_already_focused", "matched_name": matched}
        if status_line.startswith("OK|UIA_SET_FOCUS"):
            _LAST_GOOD_HWND = int(hwnd)
            matched = status_line.split("|", 2)[2] if status_line.count("|") >= 2 else ""
            return {"ok": True, "focus_method": "uia_set_focus", "matched_name": matched}
        if status_line.startswith("OK|FOUND"):
            _LAST_GOOD_HWND = int(hwnd)
            matched = status_line.split("|", 2)[2] if status_line.count("|") >= 2 else ""
            return {"ok": True, "focus_method": "uia_probe", "matched_name": matched}
        reason_map = {
            "ERR|NO_COMPOSER": "对话栏未展开或未找到输入框，保持对话栏原状（未使用 Ctrl+L）",
            "ERR|HIDDEN": "对话输入框当前隐藏或不可用，保持对话栏原状（未使用 Ctrl+L）",
            "ERR|DRAFT_PRESENT": "对话输入框已有未发送草稿，已跳过自动 /compact",
            "ERR|FOCUS_FAILED": "UIA 未能直接聚焦输入框，为防收起对话栏已跳过（未使用 Ctrl+L）",
            "ERR|NO_ROOT": "未能读取 Antigravity 窗口 UIA 树",
        }
        return {"ok": False, "reason": reason_map.get(status_line, f"UIA 校验未通过 ({status_line or 'empty'})")}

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

    def _dispatch_windows(
        command_text: str,
        *,
        allow_hotkey_fallback: bool = False,
        require_idle_input_sec: float = 0.0,
    ) -> dict[str, Any]:
        hwnd, exe_path, title = _win32_foreground_hwnd_info()
        if not is_antigravity_window(exe_path, title):
            return {
                "dispatched": False,
                "method": "win32_composer_uia",
                "reason": "前台窗口不是 Antigravity，已取消自动键入以防误触",
            }

        if require_idle_input_sec > 0 and _win32_last_input_idle_sec() < float(require_idle_input_sec):
            return {
                "dispatched": False,
                "method": "win32_composer_uia",
                "reason": "用户正在键鼠操作，跳过本次自动 /compact",
            }

        time.sleep(0.04)
        _win32_wait_keys_released(timeout_sec=0.35)

        # Re-verify foreground right before focusing/sending keys
        hwnd2, exe2, title2 = _win32_foreground_hwnd_info()
        if not is_antigravity_window(exe2, title2):
            return {
                "dispatched": False,
                "method": "win32_composer_uia",
                "reason": "焦点已离开 Antigravity 窗口",
            }

        # Focus Message input strictly via UIA (ZERO Ctrl+L so the chat panel NEVER toggles/collapses!)
        uia_res = _win32_uia_focus_composer(hwnd2)
        if not uia_res.get("ok"):
            if not allow_hotkey_fallback:
                return {
                    "dispatched": False,
                    "method": "win32_composer_uia",
                    "reason": str(uia_res.get("reason") or "未能安全聚焦输入框"),
                }
            if not _win32_send_combo(_VK_CONTROL, _VK_L):
                return {
                    "dispatched": False,
                    "method": "win32_composer",
                    "reason": "发送 Ctrl+L 失败",
                }
            time.sleep(0.16)
            focus_method = "win32_hotkey_fallback"
        else:
            focus_method = str(uia_res.get("focus_method") or "uia_set_focus")
            time.sleep(0.08)

        # Re-verify foreground right before typing
        _, exe3, title3 = _win32_foreground_hwnd_info()
        if not is_antigravity_window(exe3, title3):
            return {
                "dispatched": False,
                "method": focus_method,
                "reason": "键入前焦点已离开 Antigravity 窗口",
            }

        # Step 2: Type `/compact` char-by-char via `KEYEVENTF_UNICODE` (immune to CJK IME,
        # never touches clipboard, and triggers Antigravity's `/` slash-command popup menu!)
        ok_insert = _win32_send_unicode_text(command_text)
        if not ok_insert:
            return {
                "dispatched": False,
                "method": focus_method,
                "reason": "键入 /compact 指令失败",
            }

        # Step 3: Wait for slash-command menu to filter to `/compact`, press Enter #1 to
        # convert into the native `/compact` slash-command pill, then re-verify focus before Enter #2!
        time.sleep(0.28)
        _, exe4, title4 = _win32_foreground_hwnd_info()
        if not is_antigravity_window(exe4, title4):
            return {
                "dispatched": False,
                "method": focus_method,
                "reason": "确认斜杠命令前焦点已离开 Antigravity 窗口",
            }
        if not _win32_send_key(_VK_RETURN):
            return {
                "dispatched": False,
                "method": focus_method,
                "reason": "确认 /compact 斜杠命令失败",
            }
        time.sleep(0.24)
        _, exe5, title5 = _win32_foreground_hwnd_info()
        if not is_antigravity_window(exe5, title5):
            return {
                "dispatched": False,
                "method": focus_method,
                "reason": "提交指令前焦点已离开 Antigravity 窗口",
            }
        if not _win32_send_key(_VK_RETURN):
            return {
                "dispatched": False,
                "method": focus_method,
                "reason": "提交 /compact 指令失败",
            }
        return {
            "dispatched": True,
            "method": focus_method,
            "command": command_text,
        }


def _dispatch_macos(command_text: str, *, allow_hotkey_fallback: bool = False) -> dict[str, Any]:
    if not allow_hotkey_fallback:
        return {
            "dispatched": False,
            "method": "macos_safe_skip",
            "reason": "macOS 为防止 Cmd+L 收起已聚焦的对话栏，请使用面板按钮或手动 /compact",
        }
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


def probe_composer_uia() -> dict[str, Any]:
    """Non-intrusive health probe checking whether an Antigravity composer input is discoverable via UIA."""
    if sys.platform != "win32":
        return {"supported": False, "ok": False, "reason": f"os={sys.platform}"}
    hwnd, exe_path, title = _win32_foreground_hwnd_info()
    target_hwnd = hwnd if is_antigravity_window(exe_path, title) else _LAST_GOOD_HWND
    if target_hwnd and not is_antigravity_window(exe_path, title):
        try:
            import ctypes
            if not ctypes.windll.user32.IsWindow(int(target_hwnd)):
                target_hwnd = 0
        except Exception:
            target_hwnd = 0
    if not target_hwnd:
        return {"supported": True, "ok": False, "reason": "no_foreground_antigravity_window"}
    res = _win32_uia_focus_composer(target_hwnd, focus=False)
    return {"supported": True, "hwnd": target_hwnd, **res}


def notify_compact_ready(
    command_text: str = "/compact",
    *,
    title: str = "Billion Context Studio",
    copy_clipboard: bool = True,
    send_notification: bool = True,
) -> dict[str, Any]:
    """Cross-platform fallback helper: copy `/compact` to clipboard and emit a desktop notification."""
    import shutil

    copied = False
    clipboard_tool = ""
    notified = False
    notify_tool = ""
    cmd = str(command_text or "/compact").strip() or "/compact"

    if copy_clipboard:
        if sys.platform == "darwin" and shutil.which("pbcopy"):
            clipboard_tool = "pbcopy"
            try:
                copied = subprocess.run(["pbcopy"], input=cmd.encode("utf-8"), timeout=3, check=False).returncode == 0
            except Exception:
                copied = False
        elif sys.platform == "win32":
            clipboard_tool = "win32_clipboard"
            copied = _win32_set_clipboard_text(cmd) if "_win32_set_clipboard_text" in globals() else False
        else:
            for tool_args in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
                if shutil.which(tool_args[0]):
                    clipboard_tool = tool_args[0]
                    try:
                        copied = subprocess.run(tool_args, input=cmd.encode("utf-8"), timeout=3, check=False).returncode == 0
                    except Exception:
                        copied = False
                    break

    msg = f"上下文封存已就绪，请发送 {cmd}" + ("（已复制）" if copied else "")
    if send_notification:
        if sys.platform == "darwin" and shutil.which("osascript"):
            notify_tool = "osascript"
            try:
                script = f'display notification "{msg}" with title "{title}"'
                notified = subprocess.run(["osascript", "-e", script], timeout=3, check=False).returncode == 0
            except Exception:
                notified = False
        elif sys.platform.startswith("linux") and shutil.which("notify-send"):
            notify_tool = "notify-send"
            try:
                notified = subprocess.run(["notify-send", title, msg], timeout=3, check=False).returncode == 0
            except Exception:
                notified = False

    return {
        "platform": sys.platform,
        "copied": copied,
        "clipboard_tool": clipboard_tool or "none",
        "notified": notified,
        "notify_tool": notify_tool or "none",
        "command": cmd,
        "message": msg,
        "manual_copy_required": not copied,
    }


def dispatch_composer_compact(
    command_text: str = "/compact",
    *,
    allow_hotkey_fallback: bool = False,
    require_idle_input_sec: float = 0.0,
    transcript_path: str | Path | None = None,
    verify_checkpoint_sec: float = 0.0,
) -> dict[str, Any]:
    """Dispatch `/compact` into Antigravity's active chat composer via safe UIA direct focus.

    Never sends `Ctrl+L` by default (`allow_hotkey_fallback=False`), preventing Antigravity's
    `toggleChatFocus` shortcut from closing/collapsing an already-focused chat sidebar.
    When `transcript_path` and `verify_checkpoint_sec > 0` are provided, polls transcript.jsonl
    after sending to confirm that a new `CHECKPOINT` compaction step was actually created.
    """
    if os.environ.get("BILLION_CONTEXT_NO_GUI_SEND") == "1":
        return {"dispatched": False, "method": "disabled_env", "reason": "测试/无头环境已禁用自动键入"}

    cmd = str(command_text or "/compact").strip() or "/compact"
    before_cp = count_transcript_checkpoints(transcript_path) if (transcript_path and verify_checkpoint_sec > 0) else 0

    if sys.platform == "win32":
        try:
            res = _dispatch_windows(
                cmd,
                allow_hotkey_fallback=allow_hotkey_fallback,
                require_idle_input_sec=require_idle_input_sec,
            )
        except Exception as exc:
            return {"dispatched": False, "method": "win32_composer_uia", "reason": str(exc)[:120]}
    elif sys.platform == "darwin":
        res = _dispatch_macos(cmd, allow_hotkey_fallback=allow_hotkey_fallback)
        if not res.get("dispatched"):
            fb = notify_compact_ready(cmd)
            res["fallback"] = fb
            res["reason"] = f"{res.get('reason', '')}；{fb['message']}".strip("；")
    else:
        fb = notify_compact_ready(cmd)
        return {
            "dispatched": False,
            "method": "cross_platform_notify_fallback",
            "reason": fb["message"],
            "fallback": fb,
        }

    if res.get("dispatched") and transcript_path and verify_checkpoint_sec > 0:
        res["checkpoint_verify"] = verify_compact_checkpoint(
            transcript_path,
            before_cp,
            wait_sec=verify_checkpoint_sec,
        )
    return res

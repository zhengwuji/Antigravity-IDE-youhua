"""DWM-Composited, SDF Anti-Aliased Chat-Bar Button & Floating HUD for Billion-Context v3.0.

Eliminates traditional rough Tkinter rendering via:
  1. Win32 DWM Hardware Compositing (`DwmSetWindowAttribute` `DWMWCP_ROUND` / `DWMWCP_ROUNDSMALL`
     + custom `DWMWA_BORDER_COLOR` + native OS drop shadow — zero 1-bit jagged edges).
  2. Analytical Signed-Distance-Field (SDF) Subpixel Anti-Aliased `PhotoImage` rendering
     (pure Python math -> in-memory P6 PPM) for silky-smooth circular progress gauges,
     glowing KV-cache warmth dots, and crisp rounded progress bars.
  3. Built-in background KV-Cache Auto-Keepalive & Stall Watchdog daemon loop.
"""

from __future__ import annotations

import argparse
import ctypes
import functools
import json
import math
import os
import sys
import time
import tkinter as tk
from pathlib import Path
from typing import Any

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from core.acp_store import ACPStore, candidate_app_data_dirs, default_data_dir  # noqa: E402

DEFAULT_PLUGIN_DATA = default_data_dir()
STATE_FILE = DEFAULT_PLUGIN_DATA / "widget_state.json"
PID_FILE = DEFAULT_PLUGIN_DATA / "chatbar_widget.pid"

# Refined Obsidian HUD Palette
CHROMA_KEY_HEX = "#010203"
CHROMA_KEY_RGB = (1, 2, 3)
BG_WINDOW_KEY = "#14161d"
BG_CARD = "#14161d"
BG_ELEVATED = "#1c1f29"
BG_CHIP = "#222633"
BG_CHIP_HOVER = "#2d3244"
BG_CHIP_ACTIVE = "#1e3a5f"
DIVIDER_HEX = "#212532"

TEXT_PRIMARY = "#f3f5f9"
TEXT_SECONDARY = "#9aa2b4"
TEXT_MUTED = "#727a8c"

LEVEL_HEX = {
    "OK": "#10b981",
    "SOFT": "#38bdf8",
    "RECOMMEND": "#f59e0b",
    "URGENT": "#f43f5e",
}

WARMTH_RGB = {
    "HOT": (16, 185, 129),
    "WARM": (56, 189, 248),
    "COOLING": (245, 158, 11),
    "COLD": (108, 115, 133),
}

LEVEL_RGB = {
    "OK": (16, 185, 129),
    "SOFT": (56, 189, 248),
    "RECOMMEND": (245, 158, 11),
    "URGENT": (244, 63, 94),
}

NOTE_LINE_1 = "速度来自请求完成后的元数据，不是瞬时速度。"
NOTE_LINE_2_IDLE = "当前统计不可用，将自动重试；不影响其他增强功能。"
NOTE_LINE_3 = "占用可能在压缩后下降；百分比不代表模型能记住多少内容。"

KEEPALIVE_CYCLE = ["off", "auto", "4m", "9m", "15m", "55m"]
KEEPALIVE_LABELS = {
    "off": "续温: 关",
    "auto": "续温: 自适应",
    "4m": "续温: 4m",
    "9m": "续温: 9m",
    "15m": "续温: 15m",
    "55m": "续温: 55m",
}


def enable_windows_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def apply_dwm_window_styling(widget: tk.Wm, small_corners: bool = False, border_rgb: tuple[int, int, int] = (46, 51, 68)) -> bool:
    """Apply Windows 11 / Server 2022+ hardware-composited rounded corners, border color, & native shadow."""
    if sys.platform != "win32":
        return False
    try:
        widget.update_idletasks()
        hwnd = widget.winfo_id()
        parent = ctypes.windll.user32.GetParent(hwnd)
        target_hwnd = parent if parent else hwnd

        dwmapi = ctypes.windll.dwmapi
        # DWMWA_WINDOW_CORNER_PREFERENCE = 33; DWMWCP_ROUND = 2, DWMWCP_ROUNDSMALL = 3
        corner_pref = ctypes.c_int(3 if small_corners else 2)
        res = dwmapi.DwmSetWindowAttribute(
            target_hwnd, 33, ctypes.byref(corner_pref), ctypes.sizeof(corner_pref)
        )
        # DWMWA_BORDER_COLOR = 34 (COLORREF = 0x00BBGGRR)
        r, g, b = border_rgb
        colorref = ctypes.c_uint32((b << 16) | (g << 8) | r)
        dwmapi.DwmSetWindowAttribute(
            target_hwnd, 34, ctypes.byref(colorref), ctypes.sizeof(colorref)
        )
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20
        dark = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute(
            target_hwnd, 20, ctypes.byref(dark), ctypes.sizeof(dark)
        )
        return res == 0
    except Exception:
        return False


# ------------------------------------------------------------------
# Analytical SDF Subpixel Anti-Aliased Rasterizer (Pure Stdlib P6 PPM)
# ------------------------------------------------------------------

def _clamp01(v: float) -> float:
    return 0.0 if v <= 0.0 else (1.0 if v >= 1.0 else v)


def _lerp_rgb(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    a = _clamp01(t)
    return (
        int(c1[0] + (c2[0] - c1[0]) * a + 0.5),
        int(c1[1] + (c2[1] - c1[1]) * a + 0.5),
        int(c1[2] + (c2[2] - c1[2]) * a + 0.5),
    )


def _sd_rounded_box(px: float, py: float, cx: float, cy: float, hx: float, hy: float, r: float) -> float:
    qx = abs(px - cx) - hx + r
    qy = abs(py - cy) - hy + r
    out_d = math.hypot(max(qx, 0.0), max(qy, 0.0))
    in_d = min(max(qx, qy), 0.0)
    return out_d + in_d - r


def apply_circular_window_region(widget: tk.Wm, diameter: int) -> bool:
    """Clip a Tkinter window to a true mathematical Win32 ellipse/circle (zero square corners)."""
    if sys.platform != "win32":
        return False
    try:
        widget.update_idletasks()
        hwnd = widget.winfo_id()
        parent = ctypes.windll.user32.GetParent(hwnd)
        target_hwnd = parent if parent else hwnd
        # Disable DWM border/corner overrides that could draw a square frame around the circle
        try:
            dwmapi = ctypes.windll.dwmapi
            none_pref = ctypes.c_int(1)  # DWMWCP_DONOTROUND
            dwmapi.DwmSetWindowAttribute(target_hwnd, 33, ctypes.byref(none_pref), ctypes.sizeof(none_pref))
            no_border = ctypes.c_uint32(0xFFFFFFFE)  # DWMWA_COLOR_NONE
            dwmapi.DwmSetWindowAttribute(target_hwnd, 34, ctypes.byref(no_border), ctypes.sizeof(no_border))
        except Exception:
            pass
        rgn = ctypes.windll.gdi32.CreateEllipticRgn(0, 0, diameter + 1, diameter + 1)
        if rgn:
            ctypes.windll.user32.SetWindowRgn(target_hwnd, rgn, True)
            return True
        return False
    except Exception:
        return False


@functools.lru_cache(maxsize=64)
def render_aa_button_ppm(
    size: int,
    pct: float,
    has_usage: bool,
    arc_rgb: tuple[int, int, int],
    warmth_rgb: tuple[int, int, int],
    hovered: bool,
    active: bool,
) -> bytes:
    """Render a fixed 30x30 input-bar button matching Antigravity's native dark icon button style."""
    w = h = size
    cx = cy = (size - 1) / 2.0
    bg_outer = (24, 25, 29)
    tile_top = (44, 46, 54) if (hovered or active) else (34, 36, 42)
    tile_bot = (36, 38, 46) if (hovered or active) else (28, 30, 36)
    border_col = (78, 82, 96) if (hovered or active) else (54, 57, 66)
    track_col = (116, 120, 132)
    dash_col = arc_rgb if (has_usage and pct >= 75.0) else (206, 210, 220)

    ring_r = size * 0.31
    ring_half_w = 0.95
    sweep_deg = max(14.0, min(359.9, (pct / 100.0) * 360.0)) if (has_usage and pct > 0) else 0.0

    buf = bytearray(w * h * 3)
    idx = 0
    for y in range(h):
        grad_t = y / max(1, h - 1)
        tile_fill = _lerp_rgb(tile_top, tile_bot, grad_t)
        for x in range(w):
            d_box = _sd_rounded_box(x, y, cx, cy, cx - 0.6, cy - 0.6, 7.0)
            cov_box = _clamp01(0.5 - d_box)
            col = _lerp_rgb(bg_outer, tile_fill, cov_box)

            d_border = abs(d_box + 0.5) - 0.45
            cov_border = _clamp01(0.5 - d_border) * cov_box
            if cov_border > 0.0:
                col = _lerp_rgb(col, border_col, cov_border * 0.85)

            dx = x - cx
            dy = y - cy
            dist_c = math.hypot(dx, dy)
            d_ring = abs(dist_c - ring_r) - ring_half_w
            cov_ring = _clamp01(0.65 - d_ring)
            if cov_ring > 0.0:
                col = _lerp_rgb(col, track_col, cov_ring * 0.9)
                if sweep_deg > 0.0:
                    ang = (math.degrees(math.atan2(dx, -dy)) + 360.0) % 360.0
                    ang_cov = _clamp01((sweep_deg - ang) * 0.35 + 0.5) if sweep_deg < 358.0 else 1.0
                    if ang_cov > 0.0:
                        col = _lerp_rgb(col, arc_rgb, cov_ring * ang_cov)

            # Center horizontal dash `—` matching screenshot icon
            d_dash = _sd_rounded_box(x, y, cx, cy, 3.2, 0.8, 0.8)
            cov_dash = _clamp01(0.6 - d_dash)
            if cov_dash > 0.0:
                col = _lerp_rgb(col, dash_col, cov_dash)

            buf[idx] = col[0]
            buf[idx + 1] = col[1]
            buf[idx + 2] = col[2]
            idx += 3

    header = f"P6\n{w} {h}\n255\n".encode("ascii")
    return header + bytes(buf)


@functools.lru_cache(maxsize=64)
def render_aa_progress_bar_ppm(width: int, height: int, pct: float, fill_rgb: tuple[int, int, int]) -> bytes:
    """Render a silky-smooth anti-aliased rounded pill progress bar as P6 PPM."""
    w = max(40, width)
    h = max(4, height)
    bg = (20, 22, 29)
    track = (34, 38, 51)
    cx = (w - 1) / 2.0
    cy = (h - 1) / 2.0
    rad = h / 2.0
    fill_w = max(0.0, min(float(w), (pct / 100.0) * w))

    buf = bytearray(w * h * 3)
    idx = 0
    for y in range(h):
        for x in range(w):
            d_track = _sd_rounded_box(x, y, cx, cy, cx, cy, rad)
            cov_track = _clamp01(0.5 - d_track)
            col = _lerp_rgb(bg, track, cov_track)
            if fill_w >= 1.5 and cov_track > 0.0:
                fcx = (fill_w - 1) / 2.0
                fhx = max(rad, fill_w / 2.0)
                d_fill = _sd_rounded_box(x, y, fcx, cy, fhx, cy, rad)
                cov_fill = _clamp01(0.5 - d_fill) * cov_track
                if cov_fill > 0.0:
                    # Subtle top-to-bottom sheen on active bar
                    sheen = _lerp_rgb(
                        (min(255, fill_rgb[0] + 22), min(255, fill_rgb[1] + 22), min(255, fill_rgb[2] + 22)),
                        fill_rgb,
                        y / max(1, h - 1),
                    )
                    col = _lerp_rgb(col, sheen, cov_fill)
            buf[idx] = col[0]
            buf[idx + 1] = col[1]
            buf[idx + 2] = col[2]
            idx += 3

    return f"P6\n{w} {h}\n255\n".encode("ascii") + bytes(buf)


# ------------------------------------------------------------------
# Win32 Host Window Locator & Docking Math (Low-Overhead Cached API)
# ------------------------------------------------------------------

_EXCLUDED_EXES = frozenset({
    "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe",
    "code.exe", "cursor.exe", "explorer.exe", "powershell.exe", "pwsh.exe",
    "cmd.exe", "windowsterminal.exe", "python.exe", "pythonw.exe", "notepad.exe",
})

_ANTIGRAVITY_EXES = frozenset({
    "antigravity.exe",
    "antigravity ide.exe",
})

_PID_EXE_CACHE_TTL_SEC = 30.0
_PID_EXE_CACHE: dict[int, tuple[float, str]] = {}
_WIN32_API_READY = False
_WIN32_WNDENUMPROC: Any = None


def _init_win32_api() -> bool:
    """Bind ctypes signatures once at module level to avoid per-tick overhead."""
    global _WIN32_API_READY, _WIN32_WNDENUMPROC
    if sys.platform != "win32":
        return False
    if _WIN32_API_READY:
        return True
    try:
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32

        u32.GetForegroundWindow.restype = wintypes.HWND
        u32.IsWindow.argtypes = [wintypes.HWND]
        u32.IsWindow.restype = wintypes.BOOL
        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        u32.IsWindowVisible.restype = wintypes.BOOL
        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsIconic.restype = wintypes.BOOL
        u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u32.GetWindowRect.restype = wintypes.BOOL
        u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u32.GetWindowThreadProcessId.restype = wintypes.DWORD

        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        _WIN32_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        _WIN32_API_READY = True
        return True
    except Exception:
        return False


def _is_antigravity_exe_name(exe: str) -> bool:
    low = (exe or "").strip().lower()
    if not low or low in _EXCLUDED_EXES:
        return False
    return low in _ANTIGRAVITY_EXES


def _get_hwnd_process_name(hwnd: int) -> str:
    if not hwnd or not _init_win32_api():
        return ""
    try:
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32

        pid = wintypes.DWORD(0)
        u32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        pid_val = int(pid.value)
        if not pid_val:
            return ""

        now = time.monotonic()
        cached = _PID_EXE_CACHE.get(pid_val)
        if cached is not None and (now - cached[0]) < _PID_EXE_CACHE_TTL_SEC:
            return cached[1]

        exe_name = ""
        handle = k32.OpenProcess(0x1000, False, pid_val)
        if handle:
            try:
                buf_len = wintypes.DWORD(512)
                buf = ctypes.create_unicode_buffer(512)
                if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
                    exe_name = Path(buf.value).name.lower()
            finally:
                k32.CloseHandle(handle)

        if len(_PID_EXE_CACHE) > 256:
            expired = [k for k, (ts, _) in _PID_EXE_CACHE.items() if (now - ts) >= _PID_EXE_CACHE_TTL_SEC]
            for k in expired:
                _PID_EXE_CACHE.pop(k, None)
            if len(_PID_EXE_CACHE) > 256:
                _PID_EXE_CACHE.clear()
        _PID_EXE_CACHE[pid_val] = (now, exe_name)
        return exe_name
    except Exception:
        return ""


def _is_antigravity_process_hwnd(hwnd: int) -> bool:
    return _is_antigravity_exe_name(_get_hwnd_process_name(hwnd))


def _get_valid_host_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    if not hwnd or not _init_win32_api():
        return None
    try:
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        if not u32.IsWindow(hwnd) or not u32.IsWindowVisible(hwnd) or u32.IsIconic(hwnd):
            return None
        rect = wintypes.RECT()
        if not u32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        if (rect.right - rect.left) < 420 or (rect.bottom - rect.top) < 360:
            return None
        return (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:
        return None


def is_antigravity_process_running() -> bool:
    """Fast Toolhelp32 snapshot check for whether any Antigravity IDE host process is alive."""
    if sys.platform != "win32":
        return True
    try:
        from ctypes import wintypes

        TH32CS_SNAPPROCESS = 0x00000002
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        k32 = ctypes.windll.kernel32
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32FirstW.restype = wintypes.BOOL
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32NextW.restype = wintypes.BOOL

        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return True
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                if _is_antigravity_exe_name(entry.szExeFile):
                    return True
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
            return False
        finally:
            k32.CloseHandle(snap)
    except Exception:
        return True


def find_antigravity_window_rect(
    own_hwnds: set[int] | None = None,
    *,
    foreground_only: bool = False,
    cached_host_hwnd: int = 0,
) -> tuple[int, tuple[int, int, int, int], bool] | None:
    """Locate the Antigravity window using an O(1) foreground fast-path before falling back to EnumWindows."""
    if not _init_win32_api():
        return None
    try:
        u32 = ctypes.windll.user32
        fg_hwnd = int(u32.GetForegroundWindow() or 0)
        own_set = own_hwnds or set()

        # Fast-path 1: Foreground window itself is an Antigravity host window (zero EnumWindows)
        if fg_hwnd and fg_hwnd not in own_set and _is_antigravity_process_hwnd(fg_hwnd):
            rect = _get_valid_host_rect(fg_hwnd)
            if rect is not None:
                return fg_hwnd, rect, True

        # Fast-path 2: User clicked our own HUD button/popover -> reuse cached host hwnd
        if fg_hwnd and fg_hwnd in own_set and cached_host_hwnd:
            if _is_antigravity_process_hwnd(cached_host_hwnd):
                rect = _get_valid_host_rect(cached_host_hwnd)
                if rect is not None:
                    return cached_host_hwnd, rect, True

        # Fast-path 3: Caller only needs foreground tracking (button stays hidden when another app is active)
        if foreground_only and fg_hwnd not in own_set:
            return None

        # Slow-path fallback (only when explicitly requested or when own HUD is active without cached host)
        candidates: list[tuple[int, int, tuple[int, int, int, int]]] = []

        def _cb(hwnd: int, _lparam: int) -> bool:
            hi = int(hwnd or 0)
            if not hi or hi in own_set:
                return True
            if not u32.IsWindowVisible(hi) or u32.IsIconic(hi):
                return True
            if not _is_antigravity_process_hwnd(hi):
                return True
            rect = _get_valid_host_rect(hi)
            if rect is None:
                return True
            prio = 0 if hi == fg_hwnd else 1
            candidates.append((prio, hi, rect))
            return True

        u32.EnumWindows(_WIN32_WNDENUMPROC(_cb), 0)
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        _, best_hwnd, best_rect = candidates[0]

        is_fg = bool(
            fg_hwnd == best_hwnd
            or fg_hwnd in own_set
            or _is_antigravity_process_hwnd(fg_hwnd)
        )
        return best_hwnd, best_rect, is_fg
    except Exception:
        return None


def clamp_to_host_rect(
    x: int,
    y: int,
    btn_size: int,
    host_rect: tuple[int, int, int, int],
    screen_w: int,
    screen_h: int,
) -> tuple[int, int]:
    """Clamp floating button strictly inside the Antigravity window bounds."""
    left, top, right, bottom = host_rect
    min_x = left + 8
    max_x = max(min_x, right - btn_size - 8)
    min_y = top + 36
    max_y = max(min_y, bottom - btn_size - 8)
    nx = max(min_x, min(max_x, x))
    ny = max(min_y, min(max_y, y))
    nx = max(0, min(screen_w - btn_size, nx))
    ny = max(0, min(screen_h - btn_size, ny))
    return nx, ny


def compute_docked_position(
    host_rect: tuple[int, int, int, int],
    btn_size: int,
    rel_from_right: int,
    rel_from_bottom: int,
    screen_w: int,
    screen_h: int,
) -> tuple[int, int]:
    left, top, right, bottom = host_rect
    x = right - rel_from_right - btn_size
    y = bottom - rel_from_bottom - btn_size
    x = max(left + 12, min(right - btn_size - 12, x))
    y = max(top + 40, min(bottom - btn_size - 8, y))
    x = max(0, min(screen_w - btn_size, x))
    y = max(0, min(screen_h - btn_size, y))
    return x, y


_BRAIN_SCAN_INTERVAL_SEC = 10.0
_BRAIN_SCAN_STATE: dict[str, Any] = {
    "last_scan_mono": 0.0,
    "brain_sig": (),
    "newest_cid": None,
    "newest_tpath": None,
    "newest_brain_dir": None,
}


_EXE_TO_SURFACE_DIR: dict[str, str] = {
    "antigravity.exe": "antigravity",
    "antigravity ide.exe": "antigravity-ide",
}


def resolve_app_data_dir_for_exe(exe_name: str) -> Path | None:
    """Map an active Antigravity host executable name to its matching `~/.gemini/<surface>` dir if active."""
    surface = _EXE_TO_SURFACE_DIR.get((exe_name or "").strip().lower())
    if not surface:
        return None
    cand = Path.home() / ".gemini" / surface
    if (cand / "brain").exists() or (cand / "plugin_data" / "billion-context").exists():
        return cand
    return None


def get_foreground_surface_app_data_dir() -> Path | None:
    """Return matching app_data_dir for the currently focused Antigravity window (if multi-surface)."""
    if sys.platform != "win32" or os.environ.get("ANTIGRAVITY_APP_DATA_DIR"):
        return None
    if not _init_win32_api():
        return None
    try:
        fg_hwnd = int(ctypes.windll.user32.GetForegroundWindow() or 0)
        if not fg_hwnd:
            return None
        return resolve_app_data_dir_for_exe(_get_hwnd_process_name(fg_hwnd))
    except Exception:
        return None


def _resolve_brain_dirs() -> list[Path]:
    """Resolve active Antigravity brain directories (preferring foreground window's surface when dual-running)."""
    if not os.environ.get("ANTIGRAVITY_APP_DATA_DIR"):
        fg_app = get_foreground_surface_app_data_dir()
        if fg_app is not None and (fg_app / "brain").exists():
            return [fg_app / "brain"]
    return [d / "brain" for d in candidate_app_data_dirs() if (d / "brain").exists()]


def _stat_sig(path: Path | None) -> tuple[int, int] | None:
    if path is None:
        return None
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def fetch_snapshot(
    store: ACPStore,
    conversation_id: str | None = None,
    *,
    force_scan: bool = False,
) -> dict[str, Any]:
    sess = store.resolve_session(conversation_id)
    is_live_default = store.data_dir.resolve() == default_data_dir().resolve()
    brain_dirs = _resolve_brain_dirs()
    if not conversation_id and (is_live_default or sess is None) and brain_dirs:
        now = time.monotonic()
        brain_sig = tuple((str(d), _stat_sig(d)) for d in brain_dirs)

        need_scan = (
            force_scan
            or sess is None
            or brain_sig != _BRAIN_SCAN_STATE["brain_sig"]
            or (now - _BRAIN_SCAN_STATE["last_scan_mono"]) >= _BRAIN_SCAN_INTERVAL_SEC
        )
        if need_scan:
            newest: tuple[float, str, Path, Path] | None = None
            for bdir in brain_dirs:
                try:
                    entries = list(bdir.iterdir())
                except OSError:
                    continue
                for sub in entries:
                    if not sub.is_dir():
                        continue
                    tpath = sub / ".system_generated" / "logs" / "transcript.jsonl"
                    try:
                        mtime = tpath.stat().st_mtime
                    except OSError:
                        continue
                    if newest is None or mtime > newest[0]:
                        newest = (mtime, sub.name, tpath, bdir)
            _BRAIN_SCAN_STATE["last_scan_mono"] = now
            _BRAIN_SCAN_STATE["brain_sig"] = brain_sig
            if newest is not None:
                _BRAIN_SCAN_STATE["newest_cid"] = newest[1]
                _BRAIN_SCAN_STATE["newest_tpath"] = newest[2]
                _BRAIN_SCAN_STATE["newest_brain_dir"] = newest[3]
            else:
                _BRAIN_SCAN_STATE["newest_cid"] = None
                _BRAIN_SCAN_STATE["newest_tpath"] = None
                _BRAIN_SCAN_STATE["newest_brain_dir"] = None

        cid = _BRAIN_SCAN_STATE["newest_cid"]
        tpath = _BRAIN_SCAN_STATE["newest_tpath"]
        best_brain_dir = _BRAIN_SCAN_STATE["newest_brain_dir"]
        if cid and tpath and best_brain_dir:
            if sess is None or sess.get("conversation_id") != cid:
                store.register_session(
                    conversation_id=cid,
                    transcript_path=str(tpath),
                    artifact_dir=str(best_brain_dir / cid),
                )
            conversation_id = cid
    return store.get_estimator_snapshot(conversation_id=conversation_id)


# ------------------------------------------------------------------
# Modernized HUD Application
# ------------------------------------------------------------------

class ContextEstimatorApp:
    """Fixed, non-draggable 30x30 input-bar button & upward `上下文估算` popover locked to Antigravity."""

    BTN_SIZE = 30
    ORB_SIZE = 30
    POLL_MS = 3000
    DOCK_MS = 250
    DOCK_HIDDEN_MS = 600
    KEEPALIVE_TICK_MS = 30000
    HOST_ALIVE_CHECK_MS = 10000
    HOST_ABSENT_EXIT_SEC = 30.0

    DEFAULT_REL_RIGHT = 152
    DEFAULT_REL_BOTTOM = 24

    def __init__(
        self,
        data_dir: str | Path | None = None,
        poll_ms: int = POLL_MS,
        auto_dock: bool = True,
    ) -> None:
        self.data_dir = Path(data_dir) if data_dir else default_data_dir()
        self.store = ACPStore(data_dir=self.data_dir)
        self.poll_ms = poll_ms
        self.auto_dock = auto_dock
        self.snapshot: dict[str, Any] = fetch_snapshot(self.store, force_scan=True)
        self._ttl_local_sec: int = int((self.snapshot.get("kv_cache") or {}).get("ttl_remaining_sec") or 0)
        self._host_hwnd: int = 0
        self._host_absent_since: float | None = None
        self._last_orb_render_key: tuple[Any, ...] | None = None
        self._last_bar_render_key: tuple[Any, ...] | None = None
        self._last_pill_state: tuple[str, str] | None = None
        self._last_snapshot_sig: tuple[Any, ...] | None = None
        self._last_heartbeat_mono: float = 0.0
        self._last_heartbeat_detail: str = ""
        self._quitting: bool = False

        self.root = tk.Tk()
        self.root.title("Billion Context ChatBarBtn")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=BG_WINDOW_KEY)

        state = self._load_state()
        self.rel_right: int = state["rel_right"]
        self.rel_bottom: int = state["rel_bottom"]
        self.orb_x: int = state["x"]
        self.orb_y: int = state["y"]
        self._last_host_rect: tuple[int, int, int, int] | None = None
        self._hidden_by_focus = False
        self._hovered = False

        self.root.geometry(f"{self.BTN_SIZE}x{self.BTN_SIZE}+{self.orb_x}+{self.orb_y}")
        apply_dwm_window_styling(self.root, small_corners=True, border_rgb=(54, 57, 66))

        self._drag_origin: tuple[int, int] | None = None
        self._win_origin: tuple[int, int] | None = None
        self._did_drag = False
        self._btn_photo: tk.PhotoImage | None = None
        self._bar_photo: tk.PhotoImage | None = None

        self.popover: tk.Toplevel | None = None
        self.popover_open = False
        self.val_labels: dict[str, tk.Label] = {}

        self._build_button()
        self._build_context_menu()
        self._render_orb()
        if self.auto_dock:
            self._sync_dock_to_host()
            self._schedule_dock_tick()
            self._schedule_host_watchdog()
        self._schedule_poll()
        self._schedule_second_ticker()
        self._schedule_keepalive_daemon()

    # ------------------------------------------------------------------
    # State Persistence
    # ------------------------------------------------------------------

    def _state_file_path(self) -> Path:
        return self.data_dir / "widget_state.json"

    def _load_state(self) -> dict[str, int]:
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        default_x = max(20, int(sw * 0.52))
        default_y = max(20, sh - 88)
        out = {
            "x": default_x,
            "y": default_y,
            "rel_right": self.DEFAULT_REL_RIGHT,
            "rel_bottom": self.DEFAULT_REL_BOTTOM,
        }
        try:
            sf = self._state_file_path()
            if sf.exists():
                data = json.loads(sf.read_text(encoding="utf-8"))
                out["x"] = max(0, min(sw - self.BTN_SIZE, int(data.get("x", default_x))))
                out["y"] = max(0, min(sh - self.BTN_SIZE, int(data.get("y", default_y))))
                out["rel_right"] = int(data.get("rel_right", self.DEFAULT_REL_RIGHT))
                out["rel_bottom"] = int(data.get("rel_bottom", self.DEFAULT_REL_BOTTOM))
        except Exception:
            pass
        return out

    def _save_state(self) -> None:
        try:
            sf = self._state_file_path()
            sf.parent.mkdir(parents=True, exist_ok=True)
            sf.write_text(
                json.dumps(
                    {
                        "x": self.orb_x,
                        "y": self.orb_y,
                        "rel_right": self.rel_right,
                        "rel_bottom": self.rel_bottom,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # SDF Anti-Aliased Button
    # ------------------------------------------------------------------

    def _build_button(self) -> None:
        self.canvas = tk.Canvas(
            self.root,
            width=self.BTN_SIZE,
            height=self.BTN_SIZE,
            bg=BG_WINDOW_KEY,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self.canvas.pack(fill="both", expand=True)
        # Fixed button: left-click directly toggles the upward context estimator popover (no dragging)
        self.canvas.bind("<ButtonRelease-1>", lambda _e: self.toggle_popover())
        self.canvas.bind("<Button-3>", self._on_right_click)
        self.canvas.bind("<Enter>", self._on_enter)
        self.canvas.bind("<Leave>", self._on_leave)

    def _on_enter(self, _e: tk.Event) -> None:
        self._hovered = True
        self._render_orb()

    def _on_leave(self, _e: tk.Event) -> None:
        self._hovered = False
        self._render_orb()

    def _build_context_menu(self) -> None:
        self.menu = tk.Menu(
            self.root,
            tearoff=0,
            bg=BG_ELEVATED,
            fg=TEXT_PRIMARY,
            activebackground=BG_CHIP_HOVER,
            activeforeground=TEXT_PRIMARY,
            bd=0,
        )
        self.menu.add_command(label="上下文估算 HUD (显示/收起)", command=self.toggle_popover)
        self.menu.add_command(label="立即刷新实时状态", command=self.refresh_now)
        self.menu.add_command(label="切换自动缓存续温档位", command=self.cycle_keepalive_mode)
        self.menu.add_command(label="复制崩溃/卡死抢救简报", command=self.copy_rescue_brief_now)
        self.menu.add_command(label="生成 ACP 无损续接点", command=self.create_checkpoint_now)
        self.menu.add_separator()
        self.menu.add_command(label="重置到对话栏默认位置", command=self._reset_position)
        self.menu.add_command(label="退出对话栏按钮", command=self.quit)

    def _render_orb(self, *, force: bool = False) -> None:
        est = self.snapshot.get("estimator", {})
        kv = self.snapshot.get("kv_cache", {})
        level = str(est.get("pressure_level") or "OK").upper()
        pct = min(100.0, max(0.0, float(est.get("pressure_percent_num") or 0.0)))
        pct_q = round(pct * 2.0) / 2.0
        has_usage = est.get("usage_display") not in (None, "", "暂不可用")
        warmth = str(kv.get("warmth") or "COLD").upper()
        if self._ttl_local_sec <= 0:
            warmth = "COLD"
        elif self._ttl_local_sec <= 75:
            warmth = "COOLING"

        render_key = (pct_q, has_usage, level, warmth, self._hovered, self.popover_open)
        if not force and render_key == self._last_orb_render_key and self._btn_photo is not None:
            return
        self._last_orb_render_key = render_key

        ppm = render_aa_button_ppm(
            size=self.BTN_SIZE,
            pct=pct_q,
            has_usage=has_usage,
            arc_rgb=LEVEL_RGB.get(level, LEVEL_RGB["OK"]),
            warmth_rgb=WARMTH_RGB.get(warmth, WARMTH_RGB["COLD"]),
            hovered=self._hovered,
            active=self.popover_open,
        )
        self._btn_photo = tk.PhotoImage(data=ppm)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, image=self._btn_photo, anchor="nw")

    # ------------------------------------------------------------------
    # Strict Antigravity-Only Tracking & Bounded Dragging
    # ------------------------------------------------------------------

    def _collect_own_hwnds(self) -> set[int]:
        hwnds: set[int] = set()
        if sys.platform != "win32":
            return hwnds
        for w in (self.root, self.popover):
            if w is None:
                continue
            try:
                wid = w.winfo_id()
                hwnds.add(wid)
                parent = ctypes.windll.user32.GetParent(wid)
                if parent:
                    hwnds.add(parent)
            except Exception:
                pass
        return hwnds

    def _sync_dock_to_host(self) -> None:
        if self._drag_origin is not None:
            return
        found = find_antigravity_window_rect(
            own_hwnds=self._collect_own_hwnds(),
            foreground_only=True,
            cached_host_hwnd=self._host_hwnd,
        )
        if found is None:
            # Antigravity is not foreground, minimized, or closed -> strictly hide button & popover
            if self.popover_open:
                self.close_popover()
            if not self._hidden_by_focus:
                self.root.withdraw()
                self._hidden_by_focus = True
            return
        hwnd, rect, is_fg = found
        self._host_hwnd = hwnd
        self._last_host_rect = rect
        self._host_absent_since = None

        if not is_fg:
            # User switched to another app -> immediately hide both popover and circle button
            if self.popover_open:
                self.close_popover()
            if not self._hidden_by_focus:
                self.root.withdraw()
                self._hidden_by_focus = True
            return

        became_visible = False
        if self._hidden_by_focus:
            self.root.deiconify()
            self.root.attributes("-topmost", True)
            self._hidden_by_focus = False
            became_visible = True

        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        nx, ny = compute_docked_position(
            rect, self.BTN_SIZE, self.rel_right, self.rel_bottom, sw, sh
        )
        if nx != self.orb_x or ny != self.orb_y:
            self.orb_x, self.orb_y = nx, ny
            self.root.geometry(f"{self.BTN_SIZE}x{self.BTN_SIZE}+{self.orb_x}+{self.orb_y}")
            if self.popover_open and self.popover:
                self._position_popover()

        if became_visible:
            # Refresh snapshot promptly when returning to Antigravity after being hidden
            self._poll_once(force=True)

    def _schedule_dock_tick(self) -> None:
        def _dock_loop() -> None:
            try:
                self._sync_dock_to_host()
            except Exception:
                pass
            delay = self.DOCK_HIDDEN_MS if self._hidden_by_focus else self.DOCK_MS
            self.root.after(delay, _dock_loop)

        self.root.after(self.DOCK_MS, _dock_loop)

    def _check_host_alive_once(self) -> bool:
        """Return False and quit if no Antigravity host process has been running for HOST_ABSENT_EXIT_SEC."""
        if not self._hidden_by_focus:
            self._host_absent_since = None
            return True
        if is_antigravity_process_running():
            self._host_absent_since = None
            return True
        now = time.monotonic()
        if self._host_absent_since is None:
            self._host_absent_since = now
            return True
        if (now - self._host_absent_since) >= self.HOST_ABSENT_EXIT_SEC:
            self.quit()
            return False
        return True

    def _schedule_host_watchdog(self) -> None:
        def _watch_loop() -> None:
            alive = True
            try:
                alive = self._check_host_alive_once()
            except Exception:
                alive = True
            if alive:
                self.root.after(self.HOST_ALIVE_CHECK_MS, _watch_loop)

        self.root.after(self.HOST_ALIVE_CHECK_MS, _watch_loop)

    def _on_press(self, event: tk.Event) -> None:
        self._drag_origin = (event.x_root, event.y_root)
        self._win_origin = (self.orb_x, self.orb_y)
        self._did_drag = False

    def _on_drag(self, event: tk.Event) -> None:
        if not self._drag_origin or not self._win_origin:
            return
        dx = event.x_root - self._drag_origin[0]
        dy = event.y_root - self._drag_origin[1]
        if abs(dx) >= 3 or abs(dy) >= 3:
            self._did_drag = True
        if self._did_drag:
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            cand_x = self._win_origin[0] + dx
            cand_y = self._win_origin[1] + dy
            if self._last_host_rect is not None:
                self.orb_x, self.orb_y = clamp_to_host_rect(
                    cand_x, cand_y, self.BTN_SIZE, self._last_host_rect, sw, sh
                )
                _l, _t, right, bottom = self._last_host_rect
                self.rel_right = right - self.orb_x - self.BTN_SIZE
                self.rel_bottom = bottom - self.orb_y - self.BTN_SIZE
            else:
                self.orb_x = max(0, min(sw - self.BTN_SIZE, cand_x))
                self.orb_y = max(0, min(sh - self.BTN_SIZE, cand_y))
            self.root.geometry(f"{self.BTN_SIZE}x{self.BTN_SIZE}+{self.orb_x}+{self.orb_y}")
            if self.popover_open and self.popover:
                self._position_popover()

    def _on_release(self, _event: tk.Event) -> None:
        if self._did_drag:
            self._save_state()
        else:
            self.toggle_popover()
        self._drag_origin = None
        self._win_origin = None

    def _on_right_click(self, event: tk.Event) -> None:
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    def _reset_position(self) -> None:
        self.rel_right = self.DEFAULT_REL_RIGHT
        self.rel_bottom = self.DEFAULT_REL_BOTTOM
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        if self._last_host_rect is not None:
            self.orb_x, self.orb_y = compute_docked_position(
                self._last_host_rect, self.BTN_SIZE, self.rel_right, self.rel_bottom, sw, sh
            )
        else:
            self.orb_x = max(20, int(sw * 0.52))
            self.orb_y = max(20, sh - 88)
        self.root.geometry(f"{self.BTN_SIZE}x{self.BTN_SIZE}+{self.orb_x}+{self.orb_y}")
        self._save_state()
        if self.popover_open and self.popover:
            self._position_popover()

    # ------------------------------------------------------------------
    # Refined Floating HUD Popover (DWM Rounded + Native Shadow + Live TTL)
    # ------------------------------------------------------------------

    def toggle_popover(self) -> None:
        if self.popover_open:
            self.close_popover()
        else:
            self.open_popover()
        self._render_orb()

    def open_popover(self) -> None:
        self.snapshot = fetch_snapshot(self.store, force_scan=True)
        self._last_snapshot_sig = self._compute_live_data_sig()
        self._ttl_local_sec = int((self.snapshot.get("kv_cache") or {}).get("ttl_remaining_sec") or 0)
        self._last_bar_render_key = None
        self._last_pill_state = None
        self._render_orb()

        if self.popover is not None:
            self.popover.destroy()

        pop = tk.Toplevel(self.root)
        pop.title("Billion Context HUD")
        pop.overrideredirect(True)
        pop.attributes("-topmost", True)
        pop.configure(bg=BG_CARD)
        try:
            pop.attributes("-alpha", 0.985)
        except tk.TclError:
            pass

        self.popover = pop
        self.popover_open = True

        card = tk.Frame(pop, bg=BG_CARD, padx=18, pady=15)
        card.pack(fill="both", expand=True)

        # 1. Header Row: Title + Live Cache Warmth Pill + Refresh & Close Icons
        hdr = tk.Frame(card, bg=BG_CARD)
        hdr.pack(fill="x", pady=(0, 10))

        tk.Label(
            hdr,
            text="上下文估算",
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(side="left")

        self.lbl_cache_pill = tk.Label(
            hdr,
            text="缓存检测中",
            bg=BG_ELEVATED,
            fg=TEXT_SECONDARY,
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=8,
            pady=2,
        )
        self.lbl_cache_pill.pack(side="left", padx=(9, 0))

        close_btn = tk.Label(
            hdr,
            text="✕",
            bg=BG_CARD,
            fg=TEXT_SECONDARY,
            font=("Segoe UI", 10),
            cursor="hand2",
            padx=5,
            pady=1,
        )
        close_btn.pack(side="right")
        close_btn.bind("<Button-1>", lambda _e: self.close_popover())
        close_btn.bind("<Enter>", lambda _e: close_btn.configure(fg=TEXT_PRIMARY, bg=BG_CHIP))
        close_btn.bind("<Leave>", lambda _e: close_btn.configure(fg=TEXT_SECONDARY, bg=BG_CARD))

        refresh_btn = tk.Label(
            hdr,
            text="↻",
            bg=BG_CARD,
            fg=TEXT_SECONDARY,
            font=("Segoe UI", 11),
            cursor="hand2",
            padx=5,
            pady=1,
        )
        refresh_btn.pack(side="right", padx=(0, 2))
        refresh_btn.bind("<Button-1>", lambda _e: self.refresh_now())
        refresh_btn.bind("<Enter>", lambda _e: refresh_btn.configure(fg=TEXT_PRIMARY, bg=BG_CHIP))
        refresh_btn.bind("<Leave>", lambda _e: refresh_btn.configure(fg=TEXT_SECONDARY, bg=BG_CARD))

        # 2. Smooth Anti-Aliased Quota Progress Bar + Savings Micro-line
        self.bar_width = 316
        self.bar_canvas = tk.Canvas(
            card,
            width=self.bar_width,
            height=6,
            bg=BG_CARD,
            highlightthickness=0,
            bd=0,
        )
        self.bar_canvas.pack(fill="x", pady=(0, 5))

        self.lbl_savings_bar = tk.Label(
            card,
            text="",
            bg=BG_CARD,
            fg=TEXT_MUTED,
            font=("Microsoft YaHei UI", 8),
            anchor="w",
        )
        self.lbl_savings_bar.pack(fill="x", pady=(0, 8))

        tk.Frame(card, height=1, bg=DIVIDER_HEX).pack(fill="x", pady=(0, 6))

        # 3. Five Crisp Key-Value Metric Rows
        self.val_labels = {}
        rows_spec = [
            ("usage", "占用 / 容量"),
            ("sample_model", "采样模型"),
            ("endpoint_model", "底层端点模型"),
            ("speed", "最近有效请求速度"),
            ("ttft", "该请求首 token 等待"),
        ]
        rows_frame = tk.Frame(card, bg=BG_CARD)
        rows_frame.pack(fill="x")

        for key, label_text in rows_spec:
            row = tk.Frame(rows_frame, bg=BG_CARD)
            row.pack(fill="x", pady=3)
            tk.Label(
                row,
                text=label_text,
                bg=BG_CARD,
                fg=TEXT_SECONDARY,
                font=("Microsoft YaHei UI", 9),
                anchor="w",
            ).pack(side="left")
            val_lbl = tk.Label(
                row,
                text="—",
                bg=BG_CARD,
                fg=TEXT_PRIMARY,
                font=("Segoe UI Semibold", 9),
                anchor="e",
            )
            val_lbl.pack(side="right", padx=(18, 0))
            self.val_labels[key] = val_lbl

        tk.Frame(card, height=1, bg=DIVIDER_HEX).pack(fill="x", pady=(8, 9))

        # 4. Sleek Interactive Control Chips (Keepalive Toggle + Rescue + Checkpoint)
        chip_row = tk.Frame(card, bg=BG_CARD)
        chip_row.pack(fill="x", pady=(0, 9))

        self.btn_keepalive = self._make_chip(chip_row, "续温: 关", self.cycle_keepalive_mode)
        self.btn_keepalive.pack(side="left", padx=(0, 6))

        self._make_chip(chip_row, "🛟 抢救简报", self.copy_rescue_brief_now).pack(side="left", padx=(0, 6))
        self._make_chip(chip_row, "⚡ 生成续接点", self.create_checkpoint_now).pack(side="left")

        # 5. Clean Explanatory Footer Notes
        notes_frame = tk.Frame(card, bg=BG_CARD)
        notes_frame.pack(fill="x")
        wrap_px = 316

        self.lbl_note1 = tk.Label(
            notes_frame,
            text=NOTE_LINE_1,
            bg=BG_CARD,
            fg=TEXT_MUTED,
            font=("Microsoft YaHei UI", 8),
            justify="left",
            anchor="w",
            wraplength=wrap_px,
        )
        self.lbl_note1.pack(fill="x", pady=(0, 3))

        self.lbl_note2 = tk.Label(
            notes_frame,
            text=NOTE_LINE_2_IDLE,
            bg=BG_CARD,
            fg=TEXT_MUTED,
            font=("Microsoft YaHei UI", 8),
            justify="left",
            anchor="w",
            wraplength=wrap_px,
        )
        self.lbl_note2.pack(fill="x", pady=(0, 3))

        self.lbl_note3 = tk.Label(
            notes_frame,
            text=NOTE_LINE_3,
            bg=BG_CARD,
            fg=TEXT_MUTED,
            font=("Microsoft YaHei UI", 8),
            justify="left",
            anchor="w",
            wraplength=wrap_px,
        )
        self.lbl_note3.pack(fill="x")

        self.lbl_toast = tk.Label(
            card,
            text="",
            bg=BG_CARD,
            fg=LEVEL_HEX["OK"],
            font=("Microsoft YaHei UI", 8, "bold"),
            anchor="w",
        )

        self._render_popover_values()
        pop.update_idletasks()
        apply_dwm_window_styling(pop, small_corners=False, border_rgb=(48, 54, 72))
        self._position_popover()

    def _make_chip(self, parent: tk.Widget, text: str, cmd: Any) -> tk.Label:
        chip = tk.Label(
            parent,
            text=text,
            bg=BG_CHIP,
            fg=TEXT_PRIMARY,
            font=("Microsoft YaHei UI", 8),
            padx=9,
            pady=4,
            cursor="hand2",
        )
        chip.bind("<Button-1>", lambda _e: cmd())
        chip.bind("<Enter>", lambda _e: chip.configure(bg=BG_CHIP_HOVER))
        chip.bind("<Leave>", lambda _e: chip.configure(bg=BG_CHIP_ACTIVE if getattr(chip, "_active_ka", False) else BG_CHIP))
        return chip

    def _position_popover(self) -> None:
        if not self.popover:
            return
        self.popover.update_idletasks()
        pw = max(352, self.popover.winfo_reqwidth())
        ph = self.popover.winfo_reqheight()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        work_left, work_top, work_right, work_bottom = 0, 0, sw, sh
        if sys.platform == "win32":
            try:
                import ctypes
                from ctypes import wintypes

                class _POINT(ctypes.Structure):
                    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

                class _RECT(ctypes.Structure):
                    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG), ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

                class _MONITORINFO(ctypes.Structure):
                    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", _RECT), ("rcWork", _RECT), ("dwFlags", wintypes.DWORD)]

                hmon = ctypes.windll.user32.MonitorFromPoint(_POINT(int(self.orb_x), int(self.orb_y)), 2)
                if hmon:
                    mi = _MONITORINFO()
                    mi.cbSize = ctypes.sizeof(_MONITORINFO)
                    if ctypes.windll.user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                        work_left, work_top, work_right, work_bottom = (
                            int(mi.rcWork.left),
                            int(mi.rcWork.top),
                            int(mi.rcWork.right),
                            int(mi.rcWork.bottom),
                        )
            except Exception:
                pass

        px = self.orb_x - 4
        py = self.orb_y - ph - 10
        if py < work_top + 12:
            py = self.orb_y + self.BTN_SIZE + 10
        px = max(work_left + 12, min(work_right - pw - 12, px))
        py = max(work_top + 12, min(work_bottom - ph - 12, py))
        self.popover.geometry(f"{pw}x{ph}+{px}+{py}")

    def _update_cache_pill_text(self) -> None:
        if not self.popover_open or not self.popover:
            return
        est = self.snapshot.get("estimator", {})
        hit = est.get("cache_hit_percent", "0.0%")
        if self._ttl_local_sec > 0:
            mm, ss = divmod(self._ttl_local_sec, 60)
            if self._ttl_local_sec <= 75:
                state = (f"⏳ {mm:02d}:{ss:02d} · {hit}", LEVEL_HEX["RECOMMEND"])
            else:
                state = (f"🔥 缓存热 {mm:02d}:{ss:02d} · {hit}", LEVEL_HEX["OK"])
        else:
            state = (f"缓存已冷却 · {hit}", TEXT_MUTED)
        if state == self._last_pill_state:
            return
        self._last_pill_state = state
        self.lbl_cache_pill.configure(text=state[0], fg=state[1])

    def _render_popover_values(self) -> None:
        if not self.popover_open or not self.popover:
            return
        est = self.snapshot.get("estimator", {})
        lsm = self.snapshot.get("lsm", {})
        guard = self.snapshot.get("guard", {})
        cfg = self.snapshot.get("settings", {})
        w_list = self.snapshot.get("watchdog_sessions") or []

        level = str(est.get("pressure_level") or "OK").upper()
        pct = min(100.0, max(0.0, float(est.get("pressure_percent_num") or 0.0)))
        pct_q = round(pct * 2.0) / 2.0

        # Anti-aliased progress bar (dirty-checked & LRU-cached)
        bar_key = (self.bar_width, pct_q, level)
        if bar_key != self._last_bar_render_key or self._bar_photo is None:
            self._last_bar_render_key = bar_key
            bar_ppm = render_aa_progress_bar_ppm(
                self.bar_width, 6, pct_q, LEVEL_RGB.get(level, LEVEL_RGB["OK"])
            )
            self._bar_photo = tk.PhotoImage(data=bar_ppm)
            self.bar_canvas.delete("all")
            self.bar_canvas.create_image(0, 0, image=self._bar_photo, anchor="nw")

        tc = lsm.get("tier_counts", {})
        tot_blocks = int(tc.get("T1", 0)) + int(tc.get("T2", 0)) + int(tc.get("T3", 0))
        saved_disp = guard.get("combined_saved_display") or lsm.get("net_tokens_saved_display") or "0"
        self.lbl_savings_bar.configure(
            text=f"已净省 {saved_disp} tokens · LSM 记忆块 {tot_blocks} · 工作区累计 {est.get('workspace_cumulative_display', '0')}"
        )

        self._update_cache_pill_text()

        usage = est.get("usage_display", "暂不可用")
        self.val_labels["usage"].configure(text=usage, fg=TEXT_PRIMARY)
        self.val_labels["sample_model"].configure(
            text=est.get("sample_model_display", "—"),
            fg=TEXT_PRIMARY,
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        ep = est.get("endpoint_model_display", "—")
        self.val_labels["endpoint_model"].configure(
            text=ep,
            fg=TEXT_SECONDARY if ep == "—" else TEXT_PRIMARY,
        )
        spd = est.get("request_speed_display", "等待有效请求")
        self.val_labels["speed"].configure(
            text=spd,
            fg=TEXT_SECONDARY if spd == "等待有效请求" else TEXT_PRIMARY,
        )
        self.val_labels["ttft"].configure(text=est.get("ttft_display", "—"), fg=TEXT_SECONDARY)

        # Keepalive chip state
        cid = self.snapshot.get("conversation_id")
        cur_lease = next((w for w in w_list if w.get("conversation_id") == cid), None)
        ka_mode = (
            cur_lease["keepalive_mode"]
            if (cur_lease and cur_lease.get("keepalive_mode") not in (None, "inherit"))
            else str(cfg.get("keepalive_mode") or "off")
        )
        is_ka_on = ka_mode != "off"
        self.btn_keepalive._active_ka = is_ka_on  # type: ignore[attr-defined]
        self.btn_keepalive.configure(
            text=("🔥 " if is_ka_on else "") + KEEPALIVE_LABELS.get(ka_mode, "续温: 关"),
            bg=BG_CHIP_ACTIVE if is_ka_on else BG_CHIP,
        )

        wd_h = guard.get("watchdog_health") or {}
        wd_ok = bool(wd_h.get("watchdog_active"))
        wd_src = str(wd_h.get("worker_id") or "")
        wd_badge = f"巡检在线({wd_src.split(':')[0]})" if wd_ok else "巡检待命"
        cd = guard.get("auto_compact_countdown") or {}
        cd_state = str(cd.get("state") or "")
        if cd_state == "counting_down" and cd.get("remaining_sec") is not None:
            cd_note = f"自动清窗 {int(cd['remaining_sec'])}s"
        elif cd_state == "armed":
            cd_note = "即将自动 /compact"
        elif cd_state == "waiting_idle":
            cd_note = f"已达阈值，空闲{int(cd.get('idle_sec') or 20)}s清窗"
        elif cd.get("enabled"):
            cd_note = f"自动清窗>{cd.get('threshold_pct', 80)}%"
        else:
            cd_note = "自动清窗关"

        if usage in ("暂不可用", "等待首轮统计", "新会话待开始"):
            self.lbl_note2.configure(text=f"{wd_badge} · {cd_note} · Pins {int(lsm.get('pins_count') or 0)}")
        else:
            kv = self.snapshot.get("kv_cache") or {}
            ttl_lbl = kv.get("effective_ttl_label") or f"{int(round(int(kv.get('effective_ttl_sec') or 300) / 60))} 分钟"
            self.lbl_note2.configure(
                text=f"TTL {ttl_lbl} · {wd_badge} · {cd_note} · Pins {int(lsm.get('pins_count') or 0)}"
            )

    def _show_toast(self, text: str, is_err: bool = False) -> None:
        if not self.popover_open or not self.popover:
            return
        self.lbl_toast.configure(
            text=text,
            fg=LEVEL_HEX["URGENT"] if is_err else LEVEL_HEX["OK"],
        )
        self.lbl_toast.pack(fill="x", pady=(6, 0))
        self._position_popover()
        self.root.after(3600, lambda: self._clear_toast())

    def _clear_toast(self) -> None:
        if self.popover_open and self.popover:
            try:
                self.lbl_toast.configure(text="")
                self.lbl_toast.pack_forget()
                self._position_popover()
            except tk.TclError:
                pass

    def close_popover(self) -> None:
        self.popover_open = False
        if self.popover is not None:
            self.popover.destroy()
            self.popover = None
        self._render_orb()

    # ------------------------------------------------------------------
    # Actions & Background Timers
    # ------------------------------------------------------------------

    def refresh_now(self) -> None:
        try:
            self.snapshot = fetch_snapshot(self.store, force_scan=True)
            self._last_snapshot_sig = self._compute_live_data_sig()
            self._ttl_local_sec = int((self.snapshot.get("kv_cache") or {}).get("ttl_remaining_sec") or 0)
            self._render_orb(force=True)
            self._render_popover_values()
            if self.popover_open:
                self._position_popover()
                self._show_toast("✓ 已同步最新上下文与缓存状态")
        except Exception as exc:
            self._show_toast(f"刷新失败: {exc}", is_err=True)

    def cycle_keepalive_mode(self) -> None:
        try:
            guard = self.store.get_guard()
            cid = self.snapshot.get("conversation_id")
            cfg = self.snapshot.get("settings") or guard.get_settings()
            w_list = self.snapshot.get("watchdog_sessions") or []
            cur_lease = next((w for w in w_list if w.get("conversation_id") == cid), None)
            cur_mode = (
                cur_lease["keepalive_mode"]
                if (cur_lease and cur_lease.get("keepalive_mode") not in (None, "inherit"))
                else str(cfg.get("keepalive_mode") or "off")
            )
            next_idx = (KEEPALIVE_CYCLE.index(cur_mode) + 1) % len(KEEPALIVE_CYCLE) if cur_mode in KEEPALIVE_CYCLE else 1
            new_mode = KEEPALIVE_CYCLE[next_idx]
            if cid:
                guard.set_session_keepalive_mode(cid, new_mode)
            else:
                guard.update_settings({"keepalive_mode": new_mode})
            self.snapshot = fetch_snapshot(self.store, conversation_id=cid)
            self._render_popover_values()
            self._show_toast(f"✓ 自动缓存续温已切换为: {KEEPALIVE_LABELS[new_mode]}")
        except Exception as exc:
            self._show_toast(f"切换失败: {exc}", is_err=True)

    def copy_rescue_brief_now(self) -> None:
        try:
            cid = self.snapshot.get("conversation_id")
            rb = self.store.get_guard().build_rescue_brief(conversation_id=cid)
            self.root.clipboard_clear()
            self.root.clipboard_append(rb["rescue_markdown"])
            self.root.update()
            self._show_toast("✓ 已复制崩溃抢救简报，可直接粘贴至新对话")
        except Exception as exc:
            self._show_toast(f"生成抢救简报失败: {exc}", is_err=True)

    def create_checkpoint_now(self) -> None:
        try:
            cid = self.snapshot.get("conversation_id")
            if not cid:
                self._show_toast("暂无活动会话", is_err=True)
                return
            sw = self.store.auto_compress_sweep(
                conversation_id=cid,
                max_folds=6,
                create_checkpoint=True,
                include_prior_epochs=True,
                reason="chatbar_hud",
            )
            pins_n = int(sw.get("auto_pins_added") or 0)
            cp_id = sw.get("checkpoint_id") or "-"
            pin_tip = f"（新置顶 {pins_n} 条铁律）" if pins_n > 0 else ""
            self._show_toast(f"✓ 已封存记忆与续接点 {cp_id}{pin_tip}")
        except Exception as exc:
            self._show_toast(f"生成失败: {exc}", is_err=True)

    def _compute_live_data_sig(self) -> tuple[Any, ...]:
        """Cheap stat signature of ACP SQLite DB + current transcript + active brain root(s)."""
        fg_app = get_foreground_surface_app_data_dir()
        target_store = self.store
        if fg_app is not None and not os.environ.get("ANTIGRAVITY_APP_DATA_DIR"):
            fg_data = fg_app / "plugin_data" / "billion-context"
            if fg_data.exists() and fg_data.resolve() != self.store.data_dir.resolve():
                if self.data_dir.resolve() == default_data_dir().resolve():
                    self.store = ACPStore(data_dir=fg_data)
                    target_store = self.store
        db_path = getattr(target_store, "db_path", None)
        db_sig = _stat_sig(Path(db_path)) if db_path else None
        wal_sig = _stat_sig(Path(f"{db_path}-wal")) if db_path else None
        tpath = _BRAIN_SCAN_STATE.get("newest_tpath")
        tx_sig = _stat_sig(tpath) if isinstance(tpath, Path) else None
        brain_sigs = tuple((str(d), _stat_sig(d)) for d in _resolve_brain_dirs())
        return (str(target_store.data_dir), db_sig, wal_sig, tx_sig, brain_sigs)

    def _poll_once(self, *, force: bool = False) -> bool:
        """Poll snapshot with hidden-state pause and mtime signature gating. Returns True if refreshed."""
        if not force and self._hidden_by_focus and not self.popover_open:
            return False
        sig = self._compute_live_data_sig()
        if not force and not self.popover_open and sig == self._last_snapshot_sig:
            return False
        self._last_snapshot_sig = sig
        self.snapshot = fetch_snapshot(self.store, force_scan=force)
        self._ttl_local_sec = int((self.snapshot.get("kv_cache") or {}).get("ttl_remaining_sec") or 0)
        self._render_orb()
        if self.popover_open:
            self._render_popover_values()
        return True

    def _schedule_poll(self) -> None:
        def _tick() -> None:
            try:
                self._poll_once(force=False)
            except Exception:
                pass
            self.root.after(self.poll_ms, _tick)

        self.root.after(self.poll_ms, _tick)

    def _schedule_second_ticker(self) -> None:
        def _sec_tick() -> None:
            if self._ttl_local_sec > 0:
                self._ttl_local_sec -= 1
                if self.popover_open:
                    self._update_cache_pill_text()
                elif not self._hidden_by_focus and self._ttl_local_sec in (0, 75):
                    self._render_orb()
            self.root.after(1000, _sec_tick)

        self.root.after(1000, _sec_tick)

    def _schedule_keepalive_daemon(self) -> None:
        def _ka_tick() -> None:
            try:
                guard = self.store.get_guard()
                res = guard.tick_auto_keepalive()
                w_list = guard.list_watchdog_sessions()
                stalled = sum(1 for w in w_list if w.get("stalled"))
                detail = f"pinged={len(res.get('pinged', []))}, sessions={len(w_list)}"
                now = time.monotonic()
                if detail != self._last_heartbeat_detail or (now - self._last_heartbeat_mono) >= 60.0:
                    guard.record_watchdog_heartbeat(
                        worker_id="hud:chatbar",
                        stalled_count=stalled,
                        detail=detail,
                    )
                    self._last_heartbeat_detail = detail
                    self._last_heartbeat_mono = now
            except Exception:
                pass
            self.root.after(self.KEEPALIVE_TICK_MS, _ka_tick)

        self.root.after(3000, _ka_tick)

    def _pid_file_path(self) -> Path:
        return self.data_dir / "chatbar_widget.pid"

    def quit(self) -> None:
        self._quitting = True
        try:
            pf = self._pid_file_path()
            if pf.exists():
                pf.unlink(missing_ok=True)
        except Exception:
            pass
        self.close_popover()
        self.root.destroy()

    def run(self) -> None:
        try:
            pf = self._pid_file_path()
            pf.parent.mkdir(parents=True, exist_ok=True)
            pf.write_text(str(os.getpid()), encoding="utf-8")
        except Exception:
            pass
        self.root.mainloop()


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        if not _init_win32_api():
            return False
        try:
            from ctypes import wintypes

            k32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                exit_code = wintypes.DWORD(0)
                ok = k32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                return bool(ok and exit_code.value == 259)
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return False
    else:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Billion-Context DWM Chat-Bar HUD")
    parser.add_argument("--data-dir", default=None, help="ACP plugin_data directory")
    parser.add_argument(
        "--app-data-dir",
        default=None,
        help="Explicit Antigravity app data dir (e.g. ~/.gemini/antigravity-ide)",
    )
    parser.add_argument("--no-dock", action="store_true", help="Disable Win32 window auto-docking")
    parser.add_argument("--singleton", action="store_true", help="Exit immediately if an instance is already running")
    parser.add_argument("--once", action="store_true", help="Print live snapshot JSON and exit without GUI loop")
    args = parser.parse_args()

    if args.app_data_dir:
        app_data_override = Path(args.app_data_dir).expanduser()
        os.environ["ANTIGRAVITY_APP_DATA_DIR"] = str(app_data_override)
        resolved_data_dir = Path(args.data_dir) if args.data_dir else app_data_override / "plugin_data" / "billion-context"
    else:
        resolved_data_dir = Path(args.data_dir) if args.data_dir else default_data_dir()

    if args.once:
        store = ACPStore(data_dir=resolved_data_dir)
        print(json.dumps(fetch_snapshot(store), indent=2, ensure_ascii=False))
        return

    pid_file = resolved_data_dir / "chatbar_widget.pid"
    if args.singleton and pid_file.exists():
        try:
            old_pid = int(pid_file.read_text(encoding="utf-8").strip())
            if is_pid_alive(old_pid):
                return
        except Exception:
            pass

    enable_windows_dpi_awareness()
    app = ContextEstimatorApp(data_dir=resolved_data_dir, auto_dock=not args.no_dock)
    app.run()


if __name__ == "__main__":
    main()

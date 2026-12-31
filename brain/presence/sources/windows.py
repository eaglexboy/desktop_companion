"""Windows presence source (ADR_WINDOWS_PORT.md 2.4). No KWin script, no
D-Bus: everything is read straight from Win32 on a dedicated thread with its
own message loop (`SetWinEventHook`, `WTSRegisterSessionNotification` and
`SetTimer` all need one -- none of them fires without a thread pumping
`GetMessageW`). That thread talks back to the daemon's asyncio loop with
`asyncio.run_coroutine_threadsafe`; nothing here ever touches asyncio state
directly from the Win32 thread.

Everything that needs no DLL -- the coordinate conversion in particular --
is a plain function at module level so it can be unit-tested on any
platform. The DLL handles themselves (`ctypes.WinDLL`) are loaded lazily,
only when a `WindowsDesktopSource` is actually constructed, so importing
this module is harmless on Linux too (mirrors the existing convention of a
function-local `import fcntl` in brain/skills/network.py, never at module
level, for the same reason in the other direction).

Every Win32 function used here gets an explicit `restype`/`argtypes`
(`_configure_prototypes`). This is not cosmetic: several of them return a
handle or pointer (`GetForegroundWindow`, `MonitorFromWindow`,
`CreateWindowExW`, `OpenProcess`, `SetWinEventHook`, ...), and ctypes'
*default* restype is a 32-bit `c_int` -- on 64-bit Windows that silently
truncates the real (64-bit) return value instead of raising, producing a
handle that looks plausible but is simply wrong (comparisons against it
fail, or it crashes the next API call it's passed into).
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

from brain.presence.placement import Rect, ScreenInfo, WindowState
from brain.presence.state_machine import (
    PresenceSignals,
    PresenceState,
    PresenceStateMachine,
    TransitionCallback,
)

logger = logging.getLogger("deskmate.presence.windows")

UpdateCallback = Callable[
    [WindowState | None, list[ScreenInfo]], Awaitable[None]
]

# Same cadence as the KWin script's own debounce (adapters/kwin's
# sendTimer.interval), so a window drag/resize settles before a burst of
# EVENT_OBJECT_LOCATIONCHANGE events each trigger a fresh poll.
_DEBOUNCE_MS = 100
# No system event fires exactly at the idle_after_s boundary, and
# GetLastInputInfo is cheap enough to just poll -- same cadence as the
# Linux source's own idle ticker.
_IDLE_TICK_S = 5.0

_EVENT_SYSTEM_FOREGROUND = 0x0003
_EVENT_OBJECT_LOCATIONCHANGE = 0x800B
_OBJID_WINDOW = 0
_CHILDID_SELF = 0
_WINEVENT_OUTOFCONTEXT = 0x0000
_WINEVENT_SKIPOWNPROCESS = 0x0002

_WM_TIMER = 0x0113
_WM_DESTROY = 0x0002
_WM_WTSSESSION_CHANGE = 0x02B1
_WM_QUIT = 0x0012
_WTS_SESSION_LOCK = 0x7
_WTS_SESSION_UNLOCK = 0x8
_NOTIFY_FOR_THIS_SESSION = 0

_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_DWMWA_CLOAKED = 14

_MONITOR_DEFAULTTONEAREST = 2
_MDT_EFFECTIVE_DPI = 0

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_HWND_MESSAGE = -3

_IDLE_TIMER_ID = 1
_DEBOUNCE_TIMER_ID = 2

# The desktop/taskbar's own window classes -- never a real "active window"
# to avoid or migrate away from. Matched case-insensitively against
# GetClassNameW; these are Win32 window classes, not executable names.
# tasklistthumbnailwnd is explorer.exe's taskbar thumbnail/window-picker
# flyout (hover preview, or the flyout a click-and-hold on a combined
# taskbar button opens) -- it can briefly take the foreground while you're
# choosing a window, and without this it gets treated as the active window,
# yanking the companion toward it for the moment it's open.
_SHELL_CLASS_NAMES = frozenset(
    {
        "progman",
        "workerw",
        "shell_traywnd",
        "shell_secondarytraywnd",
        "tasklistthumbnailwnd",
    }
)
# The overlay's own process, ignored by image name (ADR 2.4: "by process
# id" -- the id itself is only a lookup key to get here, the name is the
# stable thing to compare). Kept in sync with CMakeLists.txt's add_executable
# name; brain/pipeline.py's geometry-based is_own_window() is the backstop
# if this ever misses (e.g. a future renamed build).
_OVERLAY_EXE_NAME = "deskmate_overlay.exe"


# --- pure geometry: no ctypes, no DLL, testable on any platform -------------


def to_qt_coordinate(physical: int, monitor_origin: int, scale: float) -> int:
    """ADR_WINDOWS_PORT.md 2.4's formula for one axis: Win32 gives physical
    pixels, Qt positions in per-monitor-scaled units, and there is no public
    API that hands back the latter directly. A monitor's own top-left is
    pinned (Qt and Win32 agree on where each screen *starts*); only the
    distance from that corner shrinks by the monitor's scale factor."""
    return monitor_origin + round((physical - monitor_origin) / scale)


def to_qt_rect(
    physical: Rect, monitor_origin: tuple[int, int], scale: float
) -> Rect:
    """The same conversion applied to a whole rect: the origin-relative
    offset of (x, y) shrinks by `scale`, same as to_qt_coordinate; width and
    height have no origin to hold fixed, so they just divide by `scale`."""
    ox, oy = monitor_origin
    return Rect(
        x=to_qt_coordinate(physical.x, ox, scale),
        y=to_qt_coordinate(physical.y, oy, scale),
        w=round(physical.w / scale),
        h=round(physical.h / scale),
    )


# --- Win32 structures (safe to define without any DLL loaded) --------------


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


# WINFUNCTYPE exists only on Windows; CFUNCTYPE keeps the module importable
# elsewhere (the pure-math helpers are unit-tested on every platform).
_FUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)

_WNDPROC = _FUNCTYPE(
    ctypes.c_longlong,
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
)
_WINEVENTPROC = _FUNCTYPE(
    None,
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.HWND,
    wintypes.LONG,
    wintypes.LONG,
    wintypes.DWORD,
    wintypes.DWORD,
)
_MONITORENUMPROC = _FUNCTYPE(
    wintypes.BOOL,
    wintypes.HMONITOR,
    wintypes.HDC,
    ctypes.POINTER(wintypes.RECT),
    wintypes.LPARAM,
)


@dataclass(frozen=True)
class _Monitor:
    handle: int
    name: str
    physical_rect: Rect
    scale: float


def _configure_prototypes(dlls: _Dlls) -> None:
    HWND, HANDLE, HMONITOR = wintypes.HWND, wintypes.HANDLE, wintypes.HMONITOR
    DWORD, UINT, BOOL = wintypes.DWORD, wintypes.UINT, wintypes.BOOL
    LPARAM, WPARAM = wintypes.LPARAM, wintypes.WPARAM
    LPCWSTR = wintypes.LPCWSTR
    c_void_p, c_size_t = ctypes.c_void_p, ctypes.c_size_t
    PDWORD = ctypes.POINTER(DWORD)
    PUINT = ctypes.POINTER(UINT)

    u = dlls.user32
    u.GetForegroundWindow.restype = HWND
    u.GetForegroundWindow.argtypes = []
    u.GetShellWindow.restype = HWND
    u.GetShellWindow.argtypes = []
    u.IsIconic.restype = BOOL
    u.IsIconic.argtypes = [HWND]
    u.GetClassNameW.restype = ctypes.c_int
    u.GetClassNameW.argtypes = [HWND, ctypes.c_wchar_p, ctypes.c_int]
    u.MonitorFromWindow.restype = HMONITOR
    u.MonitorFromWindow.argtypes = [HWND, DWORD]
    u.GetMonitorInfoW.restype = BOOL
    u.GetMonitorInfoW.argtypes = [HMONITOR, ctypes.POINTER(_MONITORINFOEXW)]
    u.EnumDisplayMonitors.restype = BOOL
    u.EnumDisplayMonitors.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        _MONITORENUMPROC,
        LPARAM,
    ]
    u.GetWindowThreadProcessId.restype = DWORD
    u.GetWindowThreadProcessId.argtypes = [HWND, PDWORD]
    u.GetLastInputInfo.restype = BOOL
    u.GetLastInputInfo.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
    u.SetWinEventHook.restype = HANDLE
    u.SetWinEventHook.argtypes = [
        DWORD,
        DWORD,
        HANDLE,
        _WINEVENTPROC,
        DWORD,
        DWORD,
        DWORD,
    ]
    u.UnhookWinEvent.restype = BOOL
    u.UnhookWinEvent.argtypes = [HANDLE]
    u.RegisterClassExW.restype = wintypes.ATOM
    u.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    u.CreateWindowExW.restype = HWND
    u.CreateWindowExW.argtypes = [
        DWORD,
        LPCWSTR,
        LPCWSTR,
        DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        c_void_p,
    ]
    u.DestroyWindow.restype = BOOL
    u.DestroyWindow.argtypes = [HWND]
    u.DefWindowProcW.restype = ctypes.c_longlong
    u.DefWindowProcW.argtypes = [HWND, UINT, WPARAM, LPARAM]
    u.SetTimer.restype = c_void_p
    u.SetTimer.argtypes = [HWND, c_size_t, UINT, c_void_p]
    u.KillTimer.restype = BOOL
    u.KillTimer.argtypes = [HWND, c_size_t]
    u.GetMessageW.restype = BOOL
    u.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        HWND,
        UINT,
        UINT,
    ]
    u.TranslateMessage.restype = BOOL
    u.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    u.DispatchMessageW.restype = ctypes.c_longlong
    u.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    u.PostThreadMessageW.restype = BOOL
    u.PostThreadMessageW.argtypes = [DWORD, UINT, WPARAM, LPARAM]

    d = dlls.dwmapi
    d.DwmGetWindowAttribute.restype = ctypes.c_long
    d.DwmGetWindowAttribute.argtypes = [
        HWND,
        DWORD,
        c_void_p,
        DWORD,
    ]

    s = dlls.shcore
    s.GetDpiForMonitor.restype = ctypes.c_long
    s.GetDpiForMonitor.argtypes = [HMONITOR, ctypes.c_int, PUINT, PUINT]

    k = dlls.kernel32
    k.GetCurrentThreadId.restype = DWORD
    k.GetCurrentThreadId.argtypes = []
    k.GetTickCount.restype = DWORD
    k.GetTickCount.argtypes = []
    k.OpenProcess.restype = HANDLE
    k.OpenProcess.argtypes = [DWORD, BOOL, DWORD]
    k.QueryFullProcessImageNameW.restype = BOOL
    k.QueryFullProcessImageNameW.argtypes = [
        HANDLE,
        DWORD,
        ctypes.c_wchar_p,
        PDWORD,
    ]
    k.CloseHandle.restype = BOOL
    k.CloseHandle.argtypes = [HANDLE]

    w = dlls.wtsapi32
    w.WTSRegisterSessionNotification.restype = BOOL
    w.WTSRegisterSessionNotification.argtypes = [HWND, DWORD]
    w.WTSUnRegisterSessionNotification.restype = BOOL
    w.WTSUnRegisterSessionNotification.argtypes = [HWND]


def _last_error() -> int:
    """GetLastError of the calling thread (0 anywhere but Windows, where there is none)."""
    return ctypes.get_last_error() if sys.platform == "win32" else 0


class _Dlls:
    """Loaded once, the first time a WindowsDesktopSource is constructed --
    never at module import time, so importing this module stays harmless on
    Linux (mypy/tests importing it for the pure functions above, or a stray
    `import brain.presence.sources.windows` from neutral code)."""

    # Declared here because type checkers on other platforms skip the guarded code below.
    user32: Any
    dwmapi: Any
    shcore: Any
    kernel32: Any
    wtsapi32: Any

    def __init__(self) -> None:
        if sys.platform != "win32":
            # Also what lets type checkers know that WinDLL exists below.
            raise OSError("the Windows DLLs can only be loaded on Windows")
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        self.shcore = ctypes.WinDLL("shcore", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
        _configure_prototypes(self)


class WindowsDesktopSource:
    """Runs a dedicated Win32 thread for the daemon's lifetime; await
    `run()` as a background task exactly like LinuxKdeDesktopSource -- it
    returns only once cancelled, at which point the Win32 thread is told to
    exit its message loop and joined."""

    def __init__(
        self,
        idle_after_s: float,
        on_update: UpdateCallback,
        on_transition: TransitionCallback | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.on_update = on_update
        self._clock = clock
        self._state_machine = PresenceStateMachine(
            idle_after_s, on_transition=on_transition
        )
        self._dlls = _Dlls()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._message_hwnd: int = 0
        self._locked_hint = False
        # Kept as a GC anchor: ctypes does not keep a reference to a
        # WINFUNCTYPE callback passed into a C function, so without this
        # the callback trampoline can be freed while Win32 still holds a
        # pointer to it, crashing the process the next time it fires.
        self._callback_refs: list[object] = []

    @property
    def state(self) -> PresenceState:
        return self._state_machine.state

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        ready = threading.Event()
        self._thread = threading.Thread(
            target=self._thread_main, args=(ready,), daemon=True
        )
        self._thread.start()
        if not ready.wait(timeout=5):
            logger.error(
                "Windows presence thread did not start in time -- presence "
                "will stay User_Active"
            )
        try:
            await asyncio.Event().wait()  # cancelled from outside, like the Linux idle ticker
        finally:
            if self._thread_id is not None:
                self._dlls.user32.PostThreadMessageW(
                    self._thread_id, _WM_QUIT, 0, 0
                )
            if self._thread is not None:
                self._thread.join(timeout=2)

    def _schedule(self, coro: Awaitable[None]) -> None:
        """Called from the Win32 thread; hands the coroutine to the
        daemon's asyncio loop instead of running it here."""
        if self._loop is not None:
            asyncio.run_coroutine_threadsafe(coro, self._loop)  # type: ignore[arg-type]

    async def _reevaluate(self, seconds_since_activity: float) -> None:
        signals = PresenceSignals(
            screensaver_active=False,  # no separate concept on Windows; see module docstring
            locked_hint=self._locked_hint,
            idle_hint=False,
            seconds_since_activity=seconds_since_activity,
        )
        await self._state_machine.update(signals)

    async def _deliver(
        self, window: WindowState | None, screens: list[ScreenInfo]
    ) -> None:
        await self.on_update(window, screens)

    # --- the Win32 thread: everything below this line runs on it only ------

    def _thread_main(self, ready: threading.Event) -> None:
        dlls = self._dlls
        self._thread_id = dlls.kernel32.GetCurrentThreadId()

        wndproc = _WNDPROC(self._wndproc)
        self._callback_refs.append(wndproc)
        self._message_hwnd = self._create_message_window(wndproc)

        registered = dlls.wtsapi32.WTSRegisterSessionNotification(
            self._message_hwnd, _NOTIFY_FOR_THIS_SESSION
        )
        if not registered:
            logger.warning(
                "WTSRegisterSessionNotification failed (GetLastError=%s); "
                "lock/unlock will never be detected on this session",
                _last_error(),
            )

        event_proc = _WINEVENTPROC(self._on_win_event)
        self._callback_refs.append(event_proc)
        hook_foreground = dlls.user32.SetWinEventHook(
            _EVENT_SYSTEM_FOREGROUND,
            _EVENT_SYSTEM_FOREGROUND,
            None,
            event_proc,
            0,
            0,
            _WINEVENT_OUTOFCONTEXT,
        )
        hook_location = dlls.user32.SetWinEventHook(
            _EVENT_OBJECT_LOCATIONCHANGE,
            _EVENT_OBJECT_LOCATIONCHANGE,
            None,
            event_proc,
            0,
            0,
            _WINEVENT_OUTOFCONTEXT | _WINEVENT_SKIPOWNPROCESS,
        )

        dlls.user32.SetTimer(
            self._message_hwnd, _IDLE_TIMER_ID, int(_IDLE_TICK_S * 1000), None
        )
        self._poll_and_send()  # initial state, like the KWin script's own debouncedSend() at load

        ready.set()
        msg = wintypes.MSG()
        while dlls.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            dlls.user32.TranslateMessage(ctypes.byref(msg))
            dlls.user32.DispatchMessageW(ctypes.byref(msg))

        dlls.user32.UnhookWinEvent(hook_foreground)
        dlls.user32.UnhookWinEvent(hook_location)
        dlls.wtsapi32.WTSUnRegisterSessionNotification(self._message_hwnd)
        dlls.user32.DestroyWindow(self._message_hwnd)

    def _create_message_window(self, wndproc) -> int:
        dlls = self._dlls
        class_name = "DeskmatePresenceMessageWindow"
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = ctypes.cast(wndproc, ctypes.c_void_p)
        wc.lpszClassName = class_name
        dlls.user32.RegisterClassExW(ctypes.byref(wc))
        # HWND_MESSAGE (-3): message-only window, never visible, never a
        # candidate foreground/shell window to filter out elsewhere.
        return dlls.user32.CreateWindowExW(
            0,
            class_name,
            class_name,
            0,
            0,
            0,
            0,
            0,
            _HWND_MESSAGE,
            None,
            None,
            None,
        )

    def _wndproc(self, hwnd, message, wparam, lparam) -> int:
        dlls = self._dlls
        if message == _WM_TIMER:
            if wparam == _IDLE_TIMER_ID:
                self._poll_idle()
            elif wparam == _DEBOUNCE_TIMER_ID:
                dlls.user32.KillTimer(hwnd, _DEBOUNCE_TIMER_ID)
                self._poll_and_send()
            return 0
        if message == _WM_WTSSESSION_CHANGE:
            if wparam == _WTS_SESSION_LOCK:
                logger.info("WTS session lock notification received")
                self._locked_hint = True
                self._schedule(self._reevaluate(self._idle_seconds()))
            elif wparam == _WTS_SESSION_UNLOCK:
                logger.info("WTS session unlock notification received")
                self._locked_hint = False
                self._schedule(self._reevaluate(self._idle_seconds()))
            return 0
        if message == _WM_DESTROY:
            return 0
        return dlls.user32.DefWindowProcW(hwnd, message, wparam, lparam)

    def _on_win_event(
        self, _hook, event, hwnd, id_object, id_child, _thread_id, _event_time
    ) -> None:
        # Only the foreground window's own geometry matters -- without this,
        # EVENT_OBJECT_LOCATIONCHANGE fires for every window on the desktop.
        if event == _EVENT_OBJECT_LOCATIONCHANGE and (
            id_object != _OBJID_WINDOW
            or id_child != _CHILDID_SELF
            or hwnd != self._dlls.user32.GetForegroundWindow()
        ):
            return
        # Trailing debounce, same shape as the KWin script's debouncedSend():
        # restart the timer on every event, so it only fires 100ms after the
        # last one.
        dlls = self._dlls
        dlls.user32.KillTimer(self._message_hwnd, _DEBOUNCE_TIMER_ID)
        dlls.user32.SetTimer(
            self._message_hwnd, _DEBOUNCE_TIMER_ID, _DEBOUNCE_MS, None
        )

    # --- polling: builds a fresh WindowState/ScreenInfo list from scratch,
    # exactly like the KWin script's sendState() re-reads everything rather
    # than tracking deltas --------------------------------------------------

    def _poll_idle(self) -> None:
        self._schedule(self._reevaluate(self._idle_seconds()))

    def _idle_seconds(self) -> float:
        dlls = self._dlls
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not dlls.user32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        now = dlls.kernel32.GetTickCount()
        # GetTickCount wraps every ~49.7 days; a negative delta from that is
        # indistinguishable from "just active" either way, so clamp to 0
        # rather than report a huge bogus idle time once per wrap.
        return max(0, now - info.dwTime) / 1000.0

    def _poll_and_send(self) -> None:
        dlls = self._dlls
        hwnd = dlls.user32.GetForegroundWindow()
        if not hwnd:
            # Nothing is foreground at all -- a transient gap during a shell
            # UI interaction (e.g. the taskbar's window-picker flyout while
            # you're still choosing, or Win+Tab) rather than the user
            # actually clearing focus. Reporting this as "no active window"
            # would snap the companion back to the primary screen's default
            # corner (placement.py's window=None case) for no real reason;
            # skipping the update instead leaves it exactly where it was.
            return
        monitors = self._enumerate_monitors()
        screens = [
            ScreenInfo(
                m.name,
                to_qt_rect(
                    m.physical_rect,
                    (m.physical_rect.x, m.physical_rect.y),
                    m.scale,
                ),
            )
            for m in monitors
        ]
        window = self._active_window_state(hwnd, monitors)
        self._schedule(self._deliver(window, screens))

    def _enumerate_monitors(self) -> list[_Monitor]:
        dlls = self._dlls
        found: list[_Monitor] = []

        def _callback(hmonitor, _hdc, _lprect, _lparam):
            info = _MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
            if dlls.user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                dpi_x = wintypes.UINT(96)
                dpi_y = wintypes.UINT(96)
                dlls.shcore.GetDpiForMonitor(
                    hmonitor,
                    _MDT_EFFECTIVE_DPI,
                    ctypes.byref(dpi_x),
                    ctypes.byref(dpi_y),
                )
                r = info.rcMonitor
                found.append(
                    _Monitor(
                        handle=hmonitor,
                        name=info.szDevice,
                        physical_rect=Rect(
                            r.left, r.top, r.right - r.left, r.bottom - r.top
                        ),
                        scale=(dpi_x.value / 96.0) if dpi_x.value else 1.0,
                    )
                )
            return True

        proc = _MONITORENUMPROC(_callback)
        self._callback_refs.append(proc)
        dlls.user32.EnumDisplayMonitors(None, None, proc, 0)
        self._callback_refs.pop()
        return found

    def _active_window_state(
        self, hwnd: int, monitors: list[_Monitor]
    ) -> WindowState | None:
        dlls = self._dlls
        if hwnd == dlls.user32.GetShellWindow():
            return None
        if dlls.user32.IsIconic(hwnd):
            return None

        cloaked = wintypes.DWORD(0)
        dlls.dwmapi.DwmGetWindowAttribute(
            hwnd,
            _DWMWA_CLOAKED,
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        if cloaked.value:
            return None

        class_buf = ctypes.create_unicode_buffer(256)
        dlls.user32.GetClassNameW(hwnd, class_buf, 256)
        if class_buf.value.lower() in _SHELL_CLASS_NAMES:
            return None

        if self._is_overlay_window(hwnd):
            return None

        rect = wintypes.RECT()
        hr = dlls.dwmapi.DwmGetWindowAttribute(
            hwnd,
            _DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr != 0:
            return None
        physical = Rect(
            rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
        )

        hmon = dlls.user32.MonitorFromWindow(hwnd, _MONITOR_DEFAULTTONEAREST)
        monitor = next((m for m in monitors if m.handle == hmon), None)
        if monitor is None:
            return None

        scaled = to_qt_rect(
            physical,
            (monitor.physical_rect.x, monitor.physical_rect.y),
            monitor.scale,
        )
        fullscreen = (
            physical.x == monitor.physical_rect.x
            and physical.y == monitor.physical_rect.y
            and physical.w == monitor.physical_rect.w
            and physical.h == monitor.physical_rect.h
        )
        return WindowState(
            rect=scaled,
            screen_name=monitor.name,
            fullscreen=fullscreen,
            desktop=1,  # Windows has no KDE-style per-output virtual desktop number exposed here
        )

    def _is_overlay_window(self, hwnd: int) -> bool:
        dlls = self._dlls
        pid = wintypes.DWORD(0)
        dlls.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return False
        handle = dlls.kernel32.OpenProcess(
            _PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value
        )
        if not handle:
            return False  # can't verify (e.g. a protected system process) -- assume it's real
        try:
            buf = ctypes.create_unicode_buffer(260)
            size = wintypes.DWORD(260)
            if not dlls.kernel32.QueryFullProcessImageNameW(
                handle, 0, buf, ctypes.byref(size)
            ):
                return False
            path = buf.value.lower()
            return path.endswith("\\" + _OVERLAY_EXE_NAME)
        finally:
            dlls.kernel32.CloseHandle(handle)

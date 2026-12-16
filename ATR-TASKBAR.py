import sys
import os
import gc
import json
import threading
import time
import winreg
import ctypes
import ctypes.wintypes as wintypes
from PIL import Image, ImageDraw
import pystray
from pystray import MenuItem as item
from media_widget import TaskbarMediaWidget, WNDPROC, WNDCLASSEXW

APP_NAME = "ATR-TASKBAR"

SWP_NOSIZE         = 0x0001
SWP_NOZORDER       = 0x0004
SWP_NOACTIVATE     = 0x0010
SWP_NOSENDCHANGING = 0x0400
SWP_ASYNCWINDOWPOS = 0x4000

WINEVENT_OUTOFCONTEXT      = 0x0000
EVENT_SYSTEM_FOREGROUND    = 0x0003
EVENT_SYSTEM_MINIMIZESTART = 0x0016
EVENT_SYSTEM_MINIMIZEEND   = 0x0017
EVENT_OBJECT_LOCATIONCHANGE = 0x800B
OBJID_WINDOW               = 0

HSHELL_WINDOWCREATED   = 1
HSHELL_WINDOWDESTROYED = 2
HSHELL_WINDOWREPLACED  = 13

WM_APP_REHOOK = 0x8002

FALLBACK_INTERVAL = 15.0
FOLLOWUP_DELAY    = 0.4
DEBOUNCE          = 0.03
ANIM_DURATION     = 0.20
SETTLE_STEP       = 0.05
SETTLE_MAX        = 0.6
MOVE_THRESHOLD    = 3

_user32   = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32
_ole32    = ctypes.windll.ole32

_user32.SetWinEventHook.restype  = wintypes.HANDLE
_user32.UnhookWinEvent.argtypes  = [wintypes.HANDLE]
_user32.RegisterShellHookWindow.argtypes   = [wintypes.HWND]
_user32.DeregisterShellHookWindow.argtypes = [wintypes.HWND]
_user32.RegisterWindowMessageW.restype     = wintypes.UINT
_kernel32.GetCurrentProcess.restype        = wintypes.HANDLE
_kernel32.SetPriorityClass.argtypes        = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.SetProcessWorkingSetSize.argtypes = [wintypes.HANDLE, ctypes.c_size_t, ctypes.c_size_t]

_paused           = False
_running          = True
_reposition_event = threading.Event()
_hook_thread_id   = 0

_last_x       = None
_animating    = False
_task_sw_hwnd = None
_rebar_hwnd   = None
_explorer_tid = 0
_explorer_pid = 0

_UIA_TreeScope_Children = 0x2

_media = TaskbarMediaWidget()


def _rect(hwnd):
    r = wintypes.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom

def _find(parent, cls):
    if parent is None:
        return _user32.FindWindowW(cls, None)
    return _user32.FindWindowExW(parent, None, cls, None)


def _single_instance():
    _kernel32.CreateMutexW(None, True, APP_NAME)
    if _kernel32.GetLastError() == 183:
        sys.exit(0)

def _set_dpi_aware():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            _user32.SetProcessDPIAware()
        except Exception:
            pass

def _lower_priority():
    try:
        _kernel32.SetPriorityClass(_kernel32.GetCurrentProcess(),
                                   0x00004000)
    except Exception:
        pass

def _trim_memory():
    gc.collect()
    gc.freeze()
    try:
        _kernel32.SetProcessWorkingSetSize(_kernel32.GetCurrentProcess(),
                                           ctypes.c_size_t(-1), ctypes.c_size_t(-1))
    except Exception:
        pass

def _hide_console():
    hwnd = _kernel32.GetConsoleWindow()
    if hwnd:
        _user32.ShowWindow(hwnd, 0)

def _add_to_startup():
    exe = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(sys.argv[0])
    value = f'"{exe}"'
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0,
                            winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, value)
    except OSError:
        pass


def _get_uia():
    if hasattr(_get_uia, '_obj'):
        return _get_uia._obj
    try:
        import comtypes.client
        try:
            from comtypes.gen import UIAutomationClient as UIA
        except (ImportError, OSError):
            if not getattr(sys, 'frozen', False):
                comtypes.client.GetModule('UIAutomationCore.dll')
                from comtypes.gen import UIAutomationClient as UIA
            else:
                _get_uia._obj = None
                return None
        uia = comtypes.client.CreateObject(
            '{ff48dba4-60ef-4201-aa87-54103eef594e}',
            interface=UIA.IUIAutomation,
        )
        _get_uia._obj = uia
        _get_uia._UIA = UIA
        return uia
    except Exception:
        _get_uia._obj = None
        return None


def _measure_content_width(task_sw, task_sw_rect):
    base_left = task_sw_rect[0]

    try:
        uia = _get_uia()
        if uia is None:
            return 0
        UIA = _get_uia._UIA

        container = _find(task_sw, "MSTaskListWClass") or task_sw
        elem = uia.ElementFromHandle(container)
        if elem is None:
            return 0

        cond = getattr(_get_uia, '_true_cond', None)
        if cond is None:
            cond = _get_uia._true_cond = uia.CreateTrueCondition()
        children = elem.FindAll(UIA.TreeScope_Children, cond)
        if children is None or children.Length == 0:
            return 0

        total = children.Length
        valid = []

        for i in range(total):
            try:
                r  = children.GetElement(i).CurrentBoundingRectangle
                l  = int(r.left)  if hasattr(r, 'left')  else int(r[0])
                rt = int(r.right) if hasattr(r, 'right') else int(r[2])
                if rt > l >= 0:
                    valid.append((l, rt))
            except Exception:
                pass

        if not valid:
            return 0

        if len(valid) == total:
            return max(0, max(rt for _, rt in valid) - base_left)

        avg_w = sum(rt - l for l, rt in valid) / len(valid)
        return max(0, int(round(total * avg_w)))

    except Exception:
        return 0


_SWP_MOVE_FLAGS = (SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE |
                   SWP_NOSENDCHANGING | SWP_ASYNCWINDOWPOS)

_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype  = wintypes.DWORD
_kernel32.GetCurrentThread.restype        = wintypes.HANDLE
_kernel32.SetThreadPriority.argtypes      = [wintypes.HANDLE, ctypes.c_int]


def _move(task_sw, x, y):
    _user32.SetWindowPos(task_sw, None, x, y, 0, 0, _SWP_MOVE_FLAGS)


def _animate_to(task_sw, from_x, to_x, y):
    global _animating
    delta = to_x - from_x
    if abs(delta) < 2:
        _move(task_sw, to_x, y)
        return
    _animating = True
    try:
        start = time.perf_counter()
        last = from_x
        while True:
            t = min(1.0, (time.perf_counter() - start) / ANIM_DURATION)
            ease = 1 - (1 - t) ** 3
            x = int(round(from_x + delta * ease))
            if x != last:
                _move(task_sw, x, y)
                last = x
            if t >= 1.0:
                break
            time.sleep(0.008)
        if last != to_x:
            _move(task_sw, to_x, y)
    finally:
        _animating = False


def _locate():
    taskbar = _find(None, "Shell_TrayWnd")
    if not taskbar:
        return None
    rebar = _find(taskbar, "ReBarWindow32")
    if not rebar:
        return None
    task_sw = _find(rebar, "MSTaskSwWClass")
    if not task_sw:
        return None
    return taskbar, rebar, task_sw


def _target_x(tb, rb, task_sw):
    toolbar_w = _measure_content_width(task_sw, _rect(task_sw))
    if toolbar_w <= 0:
        return None
    left_margin = int((tb[2] - tb[0] - toolbar_w) / 2)
    if _media.right_edge:
        left_margin = max(left_margin, _media.right_edge - tb[0] + 12)
    return left_margin - (rb[0] - tb[0])


def _track_explorer(task_sw, rebar):
    global _task_sw_hwnd, _rebar_hwnd, _explorer_tid, _explorer_pid, _last_x
    if task_sw != _task_sw_hwnd:
        _last_x = None
    _task_sw_hwnd, _rebar_hwnd = task_sw, rebar
    pid = wintypes.DWORD()
    tid = _user32.GetWindowThreadProcessId(task_sw, ctypes.byref(pid))
    _explorer_tid, _explorer_pid = tid, pid.value
    if tid and tid != _location_hook_tid and _hook_thread_id:
        _user32.PostThreadMessageW(_hook_thread_id, WM_APP_REHOOK, 0, 0)


def _center_taskbar():
    global _last_x
    found = _locate()
    if not found:
        return
    taskbar, rebar, task_sw = found
    _track_explorer(task_sw, rebar)

    tb, rb, tsw = _rect(taskbar), _rect(rebar), _rect(task_sw)
    y = tsw[1] - rb[1]
    current_x = tsw[0] - rb[0]

    if _last_x is not None and abs(current_x - _last_x) > 2:
        _move(task_sw, _last_x, y)
        current_x = _last_x
        time.sleep(SETTLE_STEP)

    target = _target_x(tb, rb, task_sw)
    if target is None:
        return

    if abs(target - current_x) <= MOVE_THRESHOLD:
        _last_x = current_x
        return

    deadline = time.monotonic() + SETTLE_MAX
    while time.monotonic() < deadline and _running:
        time.sleep(SETTLE_STEP)
        nxt = _target_x(tb, rb, task_sw)
        if nxt is None:
            return
        if abs(nxt - target) <= 1:
            break
        target = nxt

    tsw = _rect(task_sw)
    current_x = tsw[0] - rb[0]
    if _last_x is not None and abs(current_x - _last_x) > 2:
        current_x = _last_x
    _animate_to(task_sw, current_x, target, y)
    _last_x = target


_WinEventProc = ctypes.WINFUNCTYPE(
    None,
    wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
    wintypes.LONG,   wintypes.LONG,  wintypes.DWORD, wintypes.DWORD,
)

def _on_win_event(hHook, event, hwnd, idObject, idChild, tid, evt_time):
    if event == EVENT_OBJECT_LOCATIONCHANGE:
        if (idObject != OBJID_WINDOW or not hwnd or hwnd != _task_sw_hwnd
                or _animating or _last_x is None or not _rebar_hwnd):
            return
        if abs((_rect(hwnd)[0] - _rect(_rebar_hwnd)[0]) - _last_x) <= 2:
            return
    _reposition_event.set()

_win_event_proc = _WinEventProc(_on_win_event)

_SHELLHOOK_MSG = 0
_location_hook_tid = 0


def _shell_proc(hwnd, msg, wparam, lparam):
    if msg == _SHELLHOOK_MSG and _SHELLHOOK_MSG:
        if wparam in (HSHELL_WINDOWCREATED, HSHELL_WINDOWDESTROYED, HSHELL_WINDOWREPLACED):
            _reposition_event.set()
        return 0
    return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

_shell_wndproc = WNDPROC(_shell_proc)


def _create_shell_hook_window():
    global _SHELLHOOK_MSG
    hinst = _kernel32.GetModuleHandleW(None)
    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = _shell_wndproc
    wc.hInstance = hinst
    wc.lpszClassName = "ATRTaskbarShellHook"
    _user32.RegisterClassExW(ctypes.byref(wc))
    hwnd = _user32.CreateWindowExW(0x80, "ATRTaskbarShellHook", "", 0,
                                   0, 0, 0, 0, None, None, hinst, None)
    if not hwnd:
        return None
    _SHELLHOOK_MSG = _user32.RegisterWindowMessageW("SHELLHOOK")
    if not _user32.RegisterShellHookWindow(hwnd):
        _user32.DestroyWindow(hwnd)
        return None
    return hwnd


def _hook_location(current):
    global _location_hook_tid
    if current:
        _user32.UnhookWinEvent(current)
    tid, pid = _explorer_tid, _explorer_pid
    _location_hook_tid = tid
    if not tid:
        return None
    return _user32.SetWinEventHook(
        EVENT_OBJECT_LOCATIONCHANGE, EVENT_OBJECT_LOCATIONCHANGE, None,
        _win_event_proc, pid, tid, WINEVENT_OUTOFCONTEXT,
    ) or None


def _hook_thread_func():
    global _hook_thread_id

    shell_hwnd = _create_shell_hook_window()

    hooks = []
    for evmin, evmax in [
        (EVENT_SYSTEM_FOREGROUND,    EVENT_SYSTEM_FOREGROUND),
        (EVENT_SYSTEM_MINIMIZESTART, EVENT_SYSTEM_MINIMIZEEND),
    ]:
        h = _user32.SetWinEventHook(
            evmin, evmax, None, _win_event_proc, 0, 0, WINEVENT_OUTOFCONTEXT,
        )
        if h:
            hooks.append(h)

    msg = wintypes.MSG()
    _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
    _hook_thread_id = _kernel32.GetCurrentThreadId()
    loc_hook = _hook_location(None)

    while _running:
        ret = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
        if ret <= 0:
            break
        if not msg.hWnd and msg.message == WM_APP_REHOOK:
            if _explorer_tid != _location_hook_tid:
                loc_hook = _hook_location(loc_hook)
            continue
        _user32.TranslateMessage(ctypes.byref(msg))
        _user32.DispatchMessageW(ctypes.byref(msg))

    for h in hooks:
        _user32.UnhookWinEvent(h)
    if loc_hook:
        _user32.UnhookWinEvent(loc_hook)
    if shell_hwnd:
        _user32.DeregisterShellHookWindow(shell_hwnd)
        _user32.DestroyWindow(shell_hwnd)


def _worker_func():
    _ole32.CoInitialize(None)
    try:
        _kernel32.SetThreadPriority(_kernel32.GetCurrentThread(), 2)
    except Exception:
        pass
    timeout = FALLBACK_INTERVAL
    while _running:
        triggered = _reposition_event.wait(timeout=timeout)
        if not _running:
            break
        if triggered:
            time.sleep(DEBOUNCE)
            _reposition_event.clear()
            timeout = FOLLOWUP_DELAY
        else:
            timeout = FALLBACK_INTERVAL
        if not _paused:
            try:
                _center_taskbar()
            except Exception:
                pass
    _ole32.CoUninitialize()


def _make_icon():
    if getattr(sys, "frozen", False):
        base = sys._MEIPASS
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    icon_path = os.path.join(base, "logo", "logo.png")
    if os.path.exists(icon_path):
        return Image.open(icon_path).convert("RGBA").resize((64, 64))
    size = 64
    img  = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([0, 0, 63, 63], radius=8, fill=(20, 20, 28, 240))
    blue  = (0, 140, 255, 255)
    bar_h, gap, y0 = 7, 6, 11
    for i, w in enumerate([48, 36, 24]):
        x = (size - w) // 2
        y = y0 + i * (bar_h + gap)
        draw.rectangle([x, y, x + w - 1, y + bar_h - 1], fill=blue)
    return img

def _toggle_label(menu_item):
    return "Reanudar" if _paused else "Pausar"

def _on_toggle(icon, menu_item):
    global _paused, _last_x
    _paused = not _paused
    _last_x = None
    if not _paused:
        _reposition_event.set()
    icon.title = f"{APP_NAME} — {'Pausado' if _paused else 'Activo'}"
    icon.update_menu()

SETTINGS_KEY  = rf"Software\{APP_NAME}"
SETTINGS_DIR  = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_NAME)
SETTINGS_FILE = os.path.join(SETTINGS_DIR, "settings.json")


def _read_settings_file():
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

def _load_setting(name, default):
    data = _read_settings_file()
    if name in data:
        return data[name]
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, SETTINGS_KEY) as key:
            value, _ = winreg.QueryValueEx(key, name)
            return value
    except OSError:
        return default

def _save_setting(name, value):
    data = _read_settings_file()
    data[name] = int(value)
    try:
        os.makedirs(SETTINGS_DIR, exist_ok=True)
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, SETTINGS_FILE)
    except OSError:
        pass
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, SETTINGS_KEY) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, int(value))
            winreg.FlushKey(key)
    except OSError:
        pass

def _media_checked(menu_item):
    return _media.enabled

def _on_media_toggle(icon, menu_item):
    enabled = not _media.enabled
    _media.set_enabled(enabled)
    _save_setting("ShowMedia", enabled)
    icon.update_menu()

def _on_exit(icon, menu_item):
    global _running
    _running = False
    _media.stop()
    _reposition_event.set()
    tid = _hook_thread_id
    if tid:
        _user32.PostThreadMessageW(tid, 0x0012, 0, 0)
    icon.stop()


def main():
    _single_instance()
    _set_dpi_aware()
    _hide_console()
    _lower_priority()
    _add_to_startup()

    _media.enabled = bool(int(_load_setting("ShowMedia", 1)))

    _reposition_event.set()
    threading.Thread(target=_hook_thread_func, daemon=True).start()
    threading.Thread(target=_worker_func,      daemon=True).start()

    _media.on_layout = _reposition_event.set
    _media.start()

    t = threading.Timer(15.0, _trim_memory)
    t.daemon = True
    t.start()

    pystray.Icon(
        APP_NAME,
        _make_icon(),
        f"{APP_NAME} — Activo",
        pystray.Menu(
            item(_toggle_label, _on_toggle),
            item("Mostrar musica", _on_media_toggle, checked=_media_checked),
            item("Exit",        _on_exit),
        ),
    ).run()


if __name__ == "__main__":
    main()

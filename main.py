#!/usr/bin/env python3
import sys
import os
import time
import socket
import threading
import subprocess
import shutil
import webbrowser
from pathlib import Path

# Ensure project root is in sys.path and is current working directory
if getattr(sys, 'frozen', False):
    PROJECT_ROOT = Path(sys._MEIPASS)
else:
    PROJECT_ROOT = Path(__file__).resolve().parent

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
os.chdir(str(PROJECT_ROOT))

# Windows App ID so Taskbar / Task Manager shows Cord Player
if sys.platform == "win32":
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("LordsIndeed.CordPlayer.Desktop.2.5")
    except Exception:
        pass

# Fix for pythonw.exe (no console allocated -> sys.stdout and sys.stderr are None)
if sys.stdout is None or sys.stderr is None:
    log_dir = Path.home() / ".config" / "cord-player"
    log_dir.mkdir(parents=True, exist_ok=True)
    _log_f = open(log_dir / "cord-player.log", "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _log_f
    if sys.stderr is None:
        sys.stderr = _log_f

import uvicorn
from backend.main import app

PORT = 8765

def _find_cord_window():
    import ctypes
    user32 = ctypes.windll.user32
    hwnd = user32.FindWindowW(None, "Cord Player")
    if hwnd and user32.IsWindowVisible(hwnd):
        return hwnd
    return 0


def _terminate_stale_cord_processes():
    """Terminate leftover headless Cord Player.exe processes (without spawning a console window)."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_TERMINATE = 0x0001

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == ctypes.c_void_p(-1).value:
        return
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        my_pid = os.getpid()
        if kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                if pe.szExeFile.lower() == "cord player.exe" and pe.th32ProcessID != my_pid:
                    hproc = kernel32.OpenProcess(PROCESS_TERMINATE, False, pe.th32ProcessID)
                    if hproc:
                        kernel32.TerminateProcess(hproc, 0)
                        kernel32.CloseHandle(hproc)
                if not kernel32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        kernel32.CloseHandle(snap)


def acquire_single_instance_lock():
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            user32 = ctypes.windll.user32
            mutex = kernel32.CreateMutexW(None, False, "CordPlayerSingleInstanceMutex")
            if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
                # Wait briefly in case an instance is mid-startup
                for _ in range(15):
                    hwnd = _find_cord_window()
                    if hwnd:
                        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                        user32.SetForegroundWindow(hwnd)
                        kernel32.CloseHandle(mutex)
                        return None
                    time.sleep(0.1)

                # Existing process has no visible window (headless zombie) — clean it up and take over
                kernel32.CloseHandle(mutex)
                _terminate_stale_cord_processes()
                time.sleep(0.3)
                mutex = kernel32.CreateMutexW(None, False, "CordPlayerSingleInstanceMutex")
            return mutex
        except Exception:
            pass
    return True


def is_port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(('127.0.0.1', port)) == 0


def wait_for_port(port: int, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if is_port_in_use(port):
            return True
        time.sleep(0.05)
    return False

def start_server():
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")

class WindowAPI:
    def __init__(self):
        self._window = None
        self._is_maximized = False

    def set_window(self, window):
        self._window = window

    def is_maximized(self):
        if self._window and hasattr(self._window, 'native') and hasattr(self._window.native, 'WindowState'):
            return str(self._window.native.WindowState) == 'Maximized'
        return self._is_maximized

    def minimize(self):
        if self._window:
            self._window.minimize()

    def maximize(self):
        if not self._window:
            return False
        if self.is_maximized():
            self._window.restore()
            self._is_maximized = False
            return False
        else:
            self._window.maximize()
            self._is_maximized = True
            return True

    def close(self):
        if self._window:
            try:
                self._window.hide()
            except Exception:
                pass
            threading.Timer(0.15, os._exit, args=(0,)).start()
            try:
                self._window.destroy()
            except Exception:
                os._exit(0)

    def is_standalone(self):
        return True

_WNDPROC_REFS = []


def apply_frameless_resize_fix(window):
    """Enable native resize/snap & Win11 rounded corners without DWM's 7px top border gap."""
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    dwmapi = ctypes.windll.dwmapi

    GWL_STYLE = -16
    GWLP_WNDPROC = -4
    WS_THICKFRAME = 0x00040000
    WS_MINIMIZEBOX = 0x00020000
    WS_MAXIMIZEBOX = 0x00010000
    SWP_NOMOVE = 0x0002
    SWP_NOSIZE = 0x0001
    SWP_NOZORDER = 0x0004
    SWP_FRAMECHANGED = 0x0020
    WM_NCCALCSIZE = 0x0083
    MONITOR_DEFAULTTONEAREST = 2

    class NCCALCSIZE_PARAMS(ctypes.Structure):
        _fields_ = [("rgrc", wintypes.RECT * 3), ("lppos", ctypes.c_void_p)]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    hwnd = None
    if hasattr(window, "native") and window.native is not None:
        hwnd = window.native.Handle.ToInt32()
    if not hwnd:
        hwnd = user32.FindWindowW(None, "Cord Player")
    if not hwnd:
        return

    # Windows 11 native rounded corners (DWMWA_WINDOW_CORNER_PREFERENCE = 33, DWMWCP_ROUND = 2)
    try:
        pref = ctypes.c_int(2)
        dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
    except Exception:
        pass

    SetWindowLongPtrW = user32.SetWindowLongPtrW
    CallWindowProcW = user32.CallWindowProcW
    SetWindowLongPtrW.restype = ctypes.c_void_p
    SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
    CallWindowProcW.restype = ctypes.c_ssize_t
    CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    old_proc_box = [None]

    def custom_wnd_proc(h, msg, wparam, lparam):
        if msg == WM_NCCALCSIZE and wparam == 1:
            if user32.IsZoomed(h):
                params = ctypes.cast(lparam, ctypes.POINTER(NCCALCSIZE_PARAMS)).contents
                hmon = user32.MonitorFromWindow(h, MONITOR_DEFAULTTONEAREST)
                mi = MONITORINFO()
                mi.cbSize = ctypes.sizeof(MONITORINFO)
                if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    params.rgrc[0] = mi.rcWork
            return 0
        return CallWindowProcW(old_proc_box[0], h, msg, wparam, lparam)

    proc_cb = WNDPROC(custom_wnd_proc)
    _WNDPROC_REFS.append(proc_cb)
    old_proc_box[0] = SetWindowLongPtrW(hwnd, GWLP_WNDPROC, ctypes.cast(proc_cb, ctypes.c_void_p))

    style = user32.GetWindowLongW(hwnd, GWL_STYLE)
    style |= WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX
    user32.SetWindowLongW(hwnd, GWL_STYLE, style)
    user32.SetWindowPos(
        hwnd, 0, 0, 0, 0, 0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED,
    )

def launch_pywebview(url: str):
    import webview
    import gc
    gc.collect()

    wv_data_dir = str(Path.home() / "AppData" / "Local" / "CordPlayer" / "webview")
    os.makedirs(wv_data_dir, exist_ok=True)
    os.environ['WEBVIEW2_USER_DATA_FOLDER'] = wv_data_dir
    os.environ['WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS'] = (
        '--renderer-process-limit=1 '
        '--disable-background-networking '
        '--disable-component-update '
        '--disable-features=Translate,OptimizationHints,MediaRouter '
        '--enable-low-end-device-mode'
    )

    webview.settings['ALLOW_DOWNLOADS'] = True
    webview.settings['OPEN_EXTERNAL_LINKS_IN_BROWSER'] = True
    webview.settings['DRAG_REGION_SELECTOR'] = '.pywebview-drag-region'

    api = WindowAPI()
    window = webview.create_window(
        title="Cord Player",
        url=url,
        js_api=api,
        width=1280,
        height=840,
        min_size=(960, 640),
        resizable=True,
        frameless=True,
        easy_drag=False,
        shadow=True,
        background_color='#ECECF2'
    )
    api.set_window(window)

    def on_maximized():
        api._is_maximized = True
        try:
            window.evaluate_js("document.body.classList.add('is-maximized'); var el = document.getElementById('win-max-icon'); if (el) el.innerText = 'filter_none';")
        except Exception:
            pass

    def on_restored():
        api._is_maximized = False
        try:
            window.evaluate_js("document.body.classList.remove('is-maximized'); var el = document.getElementById('win-max-icon'); if (el) el.innerText = 'crop_square';")
        except Exception:
            pass

    def on_shown():
        apply_frameless_resize_fix(window)

    def on_closed():
        threading.Timer(0.15, os._exit, args=(0,)).start()

    window.events.shown += on_shown
    window.events.closed += on_closed
    window.events.maximized += on_maximized
    window.events.restored += on_restored

    webview.start(gui='edgechromium', private_mode=False, storage_path=wv_data_dir)

def get_browser_command(url: str):
    user_data = Path.home() / ".config" / "cord-player"
    user_data.mkdir(parents=True, exist_ok=True)
    
    # 1. Windows: Check Edge (pre-installed on all Windows), Chrome, Brave
    if sys.platform == "win32":
        candidates = [
            os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
            os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
            os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe"),
        ]
        for c in candidates:
            if os.path.exists(c):
                return [c, f"--app={url}", f"--user-data-dir={user_data}", "--window-size=1200,820"]

    # 2. macOS: Check Chrome, Brave, Edge
    elif sys.platform == "darwin":
        mac_apps = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ]
        for app_path in mac_apps:
            if os.path.exists(app_path):
                return [app_path, f"--app={url}", f"--user-data-dir={user_data}", "--window-size=1200,820"]

    # 3. Linux: Check chromium, google-chrome, brave
    else:
        for bin_name in ["chromium", "google-chrome-stable", "google-chrome", "brave-browser", "brave"]:
            path = shutil.which(bin_name)
            if path:
                return [
                    path,
                    f"--app={url}",
                    "--class=CordPlayer",
                    "--name=CordPlayer",
                    f"--user-data-dir={user_data}",
                    "--ozone-platform-hint=auto",
                    "--disable-vulkan",
                    "--enable-features=WebAudio,VaapiVideoDecoder",
                    "--autoplay-policy=no-user-gesture-required",
                    "--window-size=1200,820",
                ]

    return None

def launch_window():
    url = f"http://127.0.0.1:{PORT}"
    try:
        launch_pywebview(url)
        return
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"[Cord Player] pywebview failed ({e}), falling back to browser window...")

    cmd = get_browser_command(url)
    if cmd:
        try:
            subprocess.run(cmd)
            return
        except Exception:
            pass
    webbrowser.open(url)

def main():
    mutex = acquire_single_instance_lock()
    if mutex is None:
        sys.exit(0)

    if not is_port_in_use(PORT):
        server_thread = threading.Thread(target=start_server, daemon=True)
        server_thread.start()
        wait_for_port(PORT, timeout=10.0)

    launch_window()
    os._exit(0)

if __name__ == "__main__":
    main()

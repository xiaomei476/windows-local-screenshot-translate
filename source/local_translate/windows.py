"""Win32 global hotkey, tray icon and single-instance message window."""
import ctypes as c
from ctypes import wintypes as w
from pathlib import Path
import threading

u = c.WinDLL('user32', use_last_error=True)
k = c.WinDLL('kernel32', use_last_error=True)
s = c.WinDLL('shell32', use_last_error=True)
CALLBACK = c.WINFUNCTYPE(c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
CLASS_NAME = 'LocalScreenshotTranslateWindowV1'
MUTEX_NAME = 'Local\\LocalScreenshotTranslateV1'
WM_TRAY, WM_CONFIG, WM_SHOW, WM_STOP = 0x8001, 0x8002, 0x8003, 0x8004
ICON = Path(__file__).with_name('Local-Screenshot-Translate.ico')
DEFAULT_SHORTCUT = 'Ctrl+Shift+D'


class MONITORINFO(c.Structure):
    _fields_ = [('size', w.DWORD), ('monitor', w.RECT), ('work', w.RECT), ('flags', w.DWORD)]


class WNDCLASS(c.Structure):
    _fields_ = [('style', w.UINT), ('proc', CALLBACK), ('extra', c.c_int),
                ('wndextra', c.c_int), ('instance', w.HINSTANCE), ('icon', w.HICON),
                ('cursor', w.HANDLE), ('background', w.HBRUSH),
                ('menu', w.LPCWSTR), ('name', w.LPCWSTR)]


class NOTIFYICON(c.Structure):
    _fields_ = [('size', w.DWORD), ('hwnd', w.HWND), ('id', w.UINT),
                ('flags', w.UINT), ('callback', w.UINT), ('icon', w.HICON),
                ('tip', w.WCHAR * 128), ('state', w.DWORD), ('mask', w.DWORD),
                ('info', w.WCHAR * 256), ('version', w.UINT),
                ('title', w.WCHAR * 64), ('infoflags', w.DWORD),
                ('guid', c.c_byte * 16), ('balloon', w.HICON)]


u.DefWindowProcW.restype = c.c_ssize_t
u.DefWindowProcW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
u.CreateWindowExW.restype = w.HWND
u.CreateWindowExW.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                              c.c_int, c.c_int, c.c_int, c.c_int,
                              w.HWND, w.HMENU, w.HINSTANCE, c.c_void_p]
u.FindWindowW.argtypes = [w.LPCWSTR, w.LPCWSTR]
u.FindWindowW.restype = w.HWND
u.LoadIconW.argtypes = [w.HINSTANCE, c.c_void_p]
u.LoadIconW.restype = w.HICON
u.LoadImageW.argtypes = [w.HINSTANCE, w.LPCWSTR, w.UINT, c.c_int, c.c_int, w.UINT]
u.LoadImageW.restype = w.HANDLE
u.DestroyIcon.argtypes = [w.HICON]
u.CreatePopupMenu.restype = w.HMENU
u.AppendMenuW.argtypes = [w.HMENU, w.UINT, c.c_size_t, w.LPCWSTR]
u.TrackPopupMenu.argtypes = [w.HMENU, w.UINT, c.c_int, c.c_int, c.c_int, w.HWND, c.c_void_p]
u.TrackPopupMenu.restype = w.UINT
u.DestroyMenu.argtypes = [w.HMENU]
u.GetCursorPos.argtypes = [c.POINTER(w.POINT)]
u.SetForegroundWindow.argtypes = [w.HWND]
u.RegisterWindowMessageW.argtypes = [w.LPCWSTR]
u.GetParent.argtypes = [w.HWND]
u.GetParent.restype = w.HWND
u.SetWindowPos.argtypes = [w.HWND, w.HWND, c.c_int, c.c_int, c.c_int, c.c_int, w.UINT]
u.MonitorFromRect.argtypes = [c.POINTER(w.RECT), w.DWORD]
u.MonitorFromRect.restype = w.HANDLE
u.GetMonitorInfoW.argtypes = [w.HANDLE, c.POINTER(MONITORINFO)]
u.UnregisterClassW.argtypes = [w.LPCWSTR, w.HINSTANCE]
u.RegisterHotKey.argtypes = [w.HWND, c.c_int, w.UINT, w.UINT]
u.UnregisterHotKey.argtypes = [w.HWND, c.c_int]
u.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
u.DestroyWindow.argtypes = [w.HWND]
u.GetMessageW.argtypes = [c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT]
u.TranslateMessage.argtypes = [c.POINTER(w.MSG)]
u.DispatchMessageW.argtypes = [c.POINTER(w.MSG)]
u.DispatchMessageW.restype = c.c_ssize_t
u.RegisterClassW.argtypes = [c.POINTER(WNDCLASS)]
s.Shell_NotifyIconW.argtypes = [w.DWORD, c.POINTER(NOTIFYICON)]
k.GetModuleHandleW.argtypes = [w.LPCWSTR]
k.GetModuleHandleW.restype = w.HMODULE
k.CreateMutexW.argtypes = [c.c_void_p, w.BOOL, w.LPCWSTR]
k.CreateMutexW.restype = w.HANDLE
k.CloseHandle.argtypes = [w.HANDLE]


def position_window(window, x, y, width, height):
    window.geometry(f'{width}x{height}+0+0')
    window.update_idletasks()
    child = window.winfo_id()
    u.SetWindowPos(u.GetParent(child) or child, w.HWND(-1), x, y, width, height, 0x0040)


def monitor_work_area(bounds):
    rect = w.RECT(*bounds)
    info = MONITORINFO(c.sizeof(MONITORINFO))
    if u.GetMonitorInfoW(u.MonitorFromRect(c.byref(rect), 2), c.byref(info)):
        return info.work.left, info.work.top, info.work.right, info.work.bottom
    return 0, 0, u.GetSystemMetrics(0), u.GetSystemMetrics(1)


def cursor_pos():
    point = w.POINT()
    u.GetCursorPos(c.byref(point))
    return point.x, point.y


def tray_menu(hwnd):
    menu = u.CreatePopupMenu()
    if not menu:
        return None
    try:
        u.AppendMenuW(menu, 0, 1, '设置')
        u.AppendMenuW(menu, 0x0800, 0, None)
        u.AppendMenuW(menu, 0, 2, '退出')
        u.SetForegroundWindow(hwnd)
        x, y = cursor_pos()
        command = u.TrackPopupMenu(menu, 0x0182, x, y, 0, hwnd, None)
        return {1: 'settings', 2: 'quit'}.get(command)
    finally:
        u.DestroyMenu(menu)
        u.PostMessageW(hwnd, 0, 0, 0)


def parse_hotkey(text):
    if not isinstance(text, str):
        raise ValueError('快捷键必须是文本。')
    parts = text.upper().replace(' ', '').split('+')
    if len(parts) < 2 or len(set(parts)) != len(parts):
        raise ValueError('快捷键格式示例：Ctrl+Shift+D 或 Ctrl+Alt+D')
    modifiers = {'CTRL': 2, 'ALT': 1, 'SHIFT': 4, 'WIN': 8}
    if any(p not in modifiers for p in parts[:-1]):
        raise ValueError('修饰键只支持 Ctrl、Alt、Shift、Win。')
    key = parts[-1]
    if len(key) == 1 and key.isascii() and key.isalnum():
        vk = ord(key)
    elif key.startswith('F') and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        vk = 0x6F + int(key[1:])
    else:
        raise ValueError('末键须为字母、数字或 F1–F24。')
    return sum(modifiers[p] for p in parts[:-1]) | 0x4000, vk


class Native:
    def __init__(self, events, shortcut):
        self.events, self.shortcut = events, shortcut
        self.hwnd = None
        self.registered = False
        self.thread = None
        self.mutex = k.CreateMutexW(None, False, MUTEX_NAME)
        self.duplicate = c.get_last_error() == 183
        if self.duplicate:
            hwnd = u.FindWindowW(CLASS_NAME, None)
            if hwnd:
                u.PostMessageW(hwnd, WM_SHOW, 0, 0)

    def start(self):
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def configure(self, shortcut):
        self.pending = shortcut
        if self.hwnd:
            u.PostMessageW(self.hwnd, WM_CONFIG, 0, 0)

    def apply(self, shortcut):
        try:
            mods, vk = parse_hotkey(shortcut)
        except ValueError as e:
            self.events.put(('hotkey_error', str(e)))
            return
        if self.registered and (mods, vk) == parse_hotkey(self.shortcut):
            self.shortcut = shortcut
            self.events.put(('hotkey_ok', shortcut))
            return
        # Reserve a second ID before dropping the previous binding.
        candidate = 2 if getattr(self, 'binding', 1) == 1 else 1
        if not u.RegisterHotKey(self.hwnd, candidate, mods, vk):
            active = f' 当前仍使用 {self.shortcut}。' if self.registered else ''
            reason = '已被其他程序占用' if c.get_last_error() == 1409 else '注册失败'
            self.events.put(('hotkey_error', f'{shortcut} {reason}。{active}'))
            if not self.registered:
                self.update_tip(f'{shortcut} {reason} · 右键设置')
            return
        if self.registered:
            u.UnregisterHotKey(self.hwnd, self.binding)
        self.binding = candidate
        self.shortcut, self.registered = shortcut, True
        self.update_tip(f'本地截图翻译 · {shortcut}')
        self.events.put(('hotkey_ok', shortcut))

    def update_tip(self, text):
        self.icon.tip = text
        s.Shell_NotifyIconW(1, c.byref(self.icon))

    def run(self):
        taskbar_created = u.RegisterWindowMessageW('TaskbarCreated')

        @CALLBACK
        def proc(hwnd, msg, wp, lp):
            if msg == 0x0312:
                self.events.put(('capture', None))
            elif msg == WM_TRAY:
                if lp == 0x0205:
                    command = tray_menu(hwnd)
                    if command:
                        self.events.put((command, None))
            elif taskbar_created and msg == taskbar_created and hasattr(self, 'icon'):
                s.Shell_NotifyIconW(0, c.byref(self.icon))
            elif msg == WM_SHOW:
                self.events.put(('settings', None))
            elif msg == WM_CONFIG:
                self.apply(self.pending)
            elif msg == WM_STOP:
                if self.registered:
                    u.UnregisterHotKey(hwnd, self.binding)
                s.Shell_NotifyIconW(2, c.byref(self.icon))
                if self.custom_icon:
                    u.DestroyIcon(self.custom_icon)
                u.DestroyWindow(hwnd)
                return 0
            elif msg == 2:
                u.PostQuitMessage(0)
            return u.DefWindowProcW(hwnd, msg, wp, lp)

        self.proc = proc
        wc = WNDCLASS()
        wc.proc, wc.name, wc.instance = proc, CLASS_NAME, k.GetModuleHandleW(None)
        if not u.RegisterClassW(c.byref(wc)):
            self.events.put(('hotkey_error', '无法创建后台消息窗口。'))
            return
        self.hwnd = u.CreateWindowExW(0, CLASS_NAME, '', 0, 0, 0, 0, 0,
                                      None, None, wc.instance, None)
        if not self.hwnd:
            u.UnregisterClassW(CLASS_NAME, wc.instance)
            self.events.put(('hotkey_error', '无法创建后台消息窗口。'))
            return
        self.icon = NOTIFYICON()
        self.icon.size, self.icon.hwnd, self.icon.id = c.sizeof(NOTIFYICON), self.hwnd, 1
        self.icon.flags, self.icon.callback = 7, WM_TRAY
        self.custom_icon = u.LoadImageW(None, str(ICON), 1, u.GetSystemMetrics(49),
                                      u.GetSystemMetrics(50), 0x0010)
        self.icon.icon = self.custom_icon or u.LoadIconW(None, c.c_void_p(32516))
        self.icon.tip = '本地截图翻译 · 右键菜单'
        s.Shell_NotifyIconW(0, c.byref(self.icon))
        self.apply(self.shortcut)
        msg = w.MSG()
        while u.GetMessageW(c.byref(msg), None, 0, 0) > 0:
            u.TranslateMessage(c.byref(msg))
            u.DispatchMessageW(c.byref(msg))
        self.hwnd = None
        self.registered = False
        u.UnregisterClassW(CLASS_NAME, wc.instance)

    def stop(self):
        if self.hwnd:
            u.EndMenu()
            u.PostMessageW(self.hwnd, WM_STOP, 0, 0)
            self.thread.join(timeout=1)
        if self.mutex:
            k.CloseHandle(self.mutex)
            self.mutex = None

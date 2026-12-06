"""Small Windows screenshot translator. Captures and results remain in memory."""
import ctypes
import json
from pathlib import Path
import queue
import subprocess
import os
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk
from PIL import Image, ImageChops, ImageGrab, ImageTk, ImageEnhance

from engine import (TranslationCancelled, TranslationJob, cloud_endpoint, translate,
                    friendly_error, warm_article_model)
from layout import paint, warm_ocr
from windows import (DEFAULT_SHORTCUT, ICON, Native, cursor_pos, monitor_work_area,
                     parse_hotkey, position_window, u)

PROJECT = Path(__file__).resolve().parents[2]
WORK = PROJECT / 'work' / 'local-translate'
CONFIG = WORK / 'settings.json'
ACCENT, INK, MUTED = '#007e78', '#172437', '#536579'
PAPER, TOOLBAR = '#f7fafc', '#1c3344'
SOURCE_GLASS, TRANSLATION_GLASS = '#e2f3f2', '#edf9f7'
SELECTION_BORDER, RESULT_ALPHA = '#45e3c9', 0.74
MIN_SELECTION, RESIZE_MARGIN = 8, 7
DEFAULT_CLOUD_URL, DEFAULT_CLOUD_MODEL = 'https://api.deepseek.com', 'deepseek-flash'
RESIZE_CURSORS = {
    'n': 'size_ns', 's': 'size_ns', 'w': 'size_we', 'e': 'size_we',
    'nw': 'size_nw_se', 'se': 'size_nw_se', 'ne': 'size_ne_sw', 'sw': 'size_ne_sw',
}


def load_config():
    try:
        value = json.loads(CONFIG.read_text(encoding='utf-8'))
        parse_hotkey(value['shortcut'])
        shortcut = value['shortcut']
        if not value.get('overlay_version') and parse_hotkey(shortcut) == parse_hotkey('Ctrl+Alt+D'):
            shortcut = DEFAULT_SHORTCUT
        config = {'shortcut': shortcut, 'compare': bool(value.get('overlay_compare', False))}
        cloud = value.get('cloud')
        if isinstance(cloud, dict):
            try:
                url, model = cloud['url'], cloud['model']
                if isinstance(url, str) and isinstance(model, str) and model.strip():
                    cloud_endpoint(url)
                    config['cloud'] = {'url': url, 'model': model, 'enabled': cloud.get('enabled') is True}
            except (KeyError, ValueError):
                pass
        return config
    except (OSError, ValueError, KeyError, TypeError):
        return {'shortcut': DEFAULT_SHORTCUT, 'compare': False}


def save_config(value):
    WORK.mkdir(parents=True, exist_ok=True)
    temp = CONFIG.with_suffix('.tmp')
    settings = {'overlay_version': 1, 'shortcut': value['shortcut'], 'overlay_compare': value['compare']}
    if 'cloud' in value:
        settings['cloud'] = {option: value['cloud'][option] for option in ('url', 'model', 'enabled')}
    temp.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(CONFIG)


class App:
    def __init__(self, native=True):
        try:
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except (AttributeError, OSError):
            ctypes.windll.user32.SetProcessDPIAware()
        self.config = load_config()
        self.events = queue.Queue()
        self.native = Native(self.events, self.config['shortcut']) if native else None
        if self.native and self.native.duplicate:
            self.native.stop()
            self.duplicate = True
            return
        self.duplicate = False
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title('本地截图翻译')
        self.root.geometry('570x640')
        self.root.minsize(500, 615)
        self.root.configure(background=PAPER)
        if ICON.is_file():
            self.root.iconbitmap(default=str(ICON))
        self.root.option_add('*Font', ('Microsoft YaHei UI', 10))
        self.root.protocol('WM_DELETE_WINDOW', self.root.withdraw)
        self.overlay = self.result = self.toolbar = None
        self.source_image = self.result_image = self.result_photo = None
        self.adjustment = None
        self.busy = False
        self.job = self.pending_crop = self.deferred_result = None
        self.token = 0
        self.capture_timer = self.retry_timer = self.draw_timer = None
        self.shortcut = tk.StringVar(value=self.config['shortcut'])
        self.notice = tk.StringVar(value='正在注册全局快捷键…')
        self.compare = tk.BooleanVar(value=self.config['compare'])
        cloud = self.config.get('cloud', {})
        self.cloud_enabled = tk.BooleanVar(value=cloud.get('enabled', False))
        self.cloud_url = tk.StringVar(value=cloud.get('url', DEFAULT_CLOUD_URL))
        self.cloud_model = tk.StringVar(value=cloud.get('model', DEFAULT_CLOUD_MODEL))
        self.cloud_key = tk.StringVar()
        self.make_settings()
        if self.native:
            self.native.start()
            # Both warm-up steps take seconds; start them once the window has
            # settled so they never compete with the first paint.
            self.root.after(1500, self.warm_up)
        self.poll_timer = self.root.after(50, self.poll)
        if not native or '--settings' in sys.argv:
            self.show_settings()

    def make_settings(self):
        header = tk.Frame(self.root, background=TOOLBAR, padx=24, pady=16)
        header.pack(fill='x')
        tk.Label(header, text='本地截图翻译', font=('Microsoft YaHei UI', 17, 'bold'),
                 background=TOOLBAR, foreground='white').pack(anchor='w')
        tk.Label(header, text='框选后在原处显示中文译文', background=TOOLBAR,
                 foreground='#b8d7df').pack(anchor='w', pady=(4, 0))
        style = ttk.Style(self.root)
        style.configure('Settings.TFrame', background=PAPER)
        style.configure('Settings.TLabel', background=PAPER, foreground=INK)
        style.configure('Settings.TCheckbutton', background=PAPER, foreground=INK)
        box = ttk.Frame(self.root, padding=(24, 18), style='Settings.TFrame')
        box.pack(fill='both', expand=True)
        ttk.Label(box, text='全局快捷键', style='Settings.TLabel').pack(anchor='w')
        row = ttk.Frame(box, style='Settings.TFrame')
        row.pack(fill='x', pady=(6, 0))
        entry = ttk.Entry(row, textvariable=self.shortcut)
        entry.pack(side='left', fill='x', expand=True, ipady=3)
        entry.bind('<Return>', lambda event: self.apply_settings())
        ttk.Button(row, text='应用', command=self.apply_settings).pack(side='right', padx=(10, 0))
        ttk.Label(box, textvariable=self.notice, wraplength=460, style='Settings.TLabel',
                  foreground=ACCENT).pack(anchor='w', pady=(8, 16))
        self.autostart = tk.BooleanVar(value=self.startup_path().exists())
        ttk.Checkbutton(box, text='登录 Windows 时启动', variable=self.autostart,
                        command=self.set_autostart, style='Settings.TCheckbutton').pack(anchor='w')
        ttk.Separator(box).pack(fill='x', pady=(14, 10))
        ttk.Checkbutton(box, text='使用云端翻译', variable=self.cloud_enabled,
                        style='Settings.TCheckbutton').pack(anchor='w')
        for caption, variable, mask in [('服务地址', self.cloud_url, ''), ('模型', self.cloud_model, ''),
                                        ('API 密钥', self.cloud_key, '•')]:
            field = ttk.Frame(box, style='Settings.TFrame')
            field.pack(fill='x', pady=(4, 0))
            ttk.Label(field, text=caption, width=9, style='Settings.TLabel').pack(side='left')
            ttk.Entry(field, textvariable=variable, show=mask).pack(side='left', fill='x', expand=True)
        ttk.Label(box, text='仅发送识别出的文字。截图与公式留在本机。\n手填密钥仅本次运行有效。',
                  style='Settings.TLabel', foreground=MUTED).pack(anchor='w', pady=(8, 0))
        self.apply_translation_button = ttk.Button(box, text='应用翻译设置', command=self.apply_translation_settings)
        self.apply_translation_button.pack(anchor='e', pady=(8, 0))

    def provider_key(self, endpoint, url):
        current = url == self.cloud_url.get().strip()
        entered = self.cloud_key.get().strip() if current else ''
        env_key = 'DEEPSEEK_API_KEY' if endpoint.hostname == 'api.deepseek.com' else 'LOCAL_TRANSLATE_API_KEY'
        return entered or os.environ.get(env_key, '').strip()

    def apply_translation_settings(self):
        if not self.cloud_enabled.get():
            if 'cloud' in self.config:
                self.config['cloud']['enabled'] = False
                save_config(self.config)
            self.session_cloud = None
            self.notice.set('已切换到本地翻译。')
            return
        url, model = self.cloud_url.get().strip(), self.cloud_model.get().strip()
        try:
            endpoint = cloud_endpoint(url)
            key = self.provider_key(endpoint, url)
            if not model or not key:
                raise ValueError('请填写云端模型名称和 API 密钥。')
        except ValueError as error:
            self.notice.set(str(error))
            return
        self.config['cloud'] = {'url': url, 'model': model, 'enabled': True}
        self.session_cloud = (endpoint, model, key)
        save_config(self.config)
        self.notice.set('已启用云端文字翻译。')

    @staticmethod
    def startup_path():
        return Path(os.environ['APPDATA']) / 'Microsoft/Windows/Start Menu/Programs/Startup/本地截图翻译.lnk'

    def set_autostart(self):
        path = self.startup_path()
        try:
            if not self.autostart.get():
                path.unlink(missing_ok=True)
            else:
                # Pass strings via the environment; never interpolate shell code.
                env = os.environ.copy()
                env['LOCAL_TRANSLATE_LINK'] = str(path)
                named_exe = PROJECT / 'deliverables/本地截图翻译.exe'
                if named_exe.is_file():
                    env['LOCAL_TRANSLATE_TARGET'] = str(named_exe)
                    env['LOCAL_TRANSLATE_ARGUMENTS'] = '--background'
                else:
                    env['LOCAL_TRANSLATE_TARGET'] = str(Path(sys.executable).with_name('pythonw.exe'))
                    script = PROJECT / 'deliverables/Local-Screenshot-Translate.pyw'
                    env['LOCAL_TRANSLATE_ARGUMENTS'] = f'"{script}" --background'
                env['LOCAL_TRANSLATE_CWD'] = str(PROJECT)
                env['LOCAL_TRANSLATE_ICON'] = str(ICON)
                code = ('$w=New-Object -ComObject WScript.Shell;'
                        '$s=$w.CreateShortcut($env:LOCAL_TRANSLATE_LINK);'
                        '$s.TargetPath=$env:LOCAL_TRANSLATE_TARGET;'
                        '$s.Arguments=$env:LOCAL_TRANSLATE_ARGUMENTS;'
                        '$s.WorkingDirectory=$env:LOCAL_TRANSLATE_CWD;'
                        '$s.IconLocation=$env:LOCAL_TRANSLATE_ICON+\',0\';$s.Save()')
                subprocess.run(['powershell.exe', '-NoProfile', '-Command', code], env=env,
                               check=True, creationflags=subprocess.CREATE_NO_WINDOW,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.notice.set('已启用登录启动。' if self.autostart.get() else '已关闭登录启动。')
        except (OSError, subprocess.SubprocessError):
            self.autostart.set(path.exists())
            self.notice.set('登录启动设置失败，请检查启动文件夹权限。')

    def apply_settings(self):
        shortcut = self.shortcut.get().strip()
        try:
            parse_hotkey(shortcut)
        except ValueError as e:
            self.notice.set(str(e))
            return
        if self.native:
            if self.retry_timer:
                self.root.after_cancel(self.retry_timer)
                self.retry_timer = None
            self.native.configure(shortcut)

    def warm_up(self):
        """Load OCR and the text model before the first capture, in the background."""
        targets = (warm_ocr,) if self.config.get('cloud', {}).get('enabled') else (warm_ocr, warm_article_model)
        for target in targets:
            threading.Thread(target=target, daemon=True).start()

    def retry_hotkey(self, shortcut):
        self.retry_timer = None
        self.native.configure(shortcut)

    def show_settings(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def poll(self):
        self.poll_timer = None
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == 'capture':
                    self.capture()
                elif kind == 'settings':
                    self.show_settings()
                elif kind == 'quit':
                    self.quit()
                    return
                elif kind == 'hotkey_ok':
                    self.config['shortcut'] = value
                    save_config(self.config)
                    self.notice.set(f'{value} 已启用')
                elif kind == 'hotkey_error':
                    self.notice.set(value)
                    if self.native and not self.native.registered and '占用' in value:
                        self.retry_timer = self.root.after(3000, self.retry_hotkey, self.shortcut.get().strip())
                elif kind in ('done', 'error', 'cancelled'):
                    self.busy = False
                    self.job = None
                    if kind != 'cancelled' and value[0] == self.token:
                        if self.adjustment is None:
                            self.present_result(kind, value)
                        else:
                            self.deferred_result = kind, value
                    self.start_pending()
        except queue.Empty:
            pass
        self.poll_timer = self.root.after(50, self.poll)

    def present_result(self, kind, value):
        _, payload, elapsed = value
        if kind == 'done':
            self.show_result(payload, elapsed)
            return
        self.reveal_result(outside_selection=True)
        self.status.set('识别失败')
        area = self.texts['translation']
        area.configure(state='normal')
        area.delete('1.0', 'end')
        area.insert('1.0', payload)
        area.configure(state='disabled')
        self.log_run({'message': str(payload)}, elapsed, 'error')

    def cancel(self, event=None):
        self.token += 1
        if self.job is not None:
            self.job.cancel()
        self.pending_crop = self.deferred_result = None
        for name in ('capture_timer', 'draw_timer'):
            timer = getattr(self, name)
            if timer is not None:
                self.root.after_cancel(timer)
                setattr(self, name, None)
        for name in ('toolbar', 'result', 'overlay'):
            window = getattr(self, name)
            if window:
                window.destroy()
                setattr(self, name, None)
        self.screen = None
        self.dim = None
        self.reveal = None
        self.data = None
        self.adjustment = None
        self.source_image = self.result_image = self.result_photo = None

    def capture(self):
        if self.capture_timer or (self.overlay and not self.result):
            return
        self.cancel()
        self.root.withdraw()
        self.capture_timer = self.root.after(100, self.begin_capture)

    def begin_capture(self):
        self.capture_timer = None
        try:
            self.screen = ImageGrab.grab(all_screens=True).convert('RGB')
        except Exception as e:
            self.notice.set(f'无法截取桌面：{e}')
            self.show_settings()
            return
        self.desktop_x, self.desktop_y = u.GetSystemMetrics(76), u.GetSystemMetrics(77)
        width, height = self.screen.size
        self.overlay = tk.Toplevel(self.root)
        self.overlay.overrideredirect(True)
        self.overlay.attributes('-topmost', True)
        self.canvas = tk.Canvas(self.overlay, highlightthickness=0, cursor='crosshair')
        self.canvas.pack(fill='both', expand=True)
        self.dim = ImageTk.PhotoImage(ImageEnhance.Brightness(self.screen).enhance(.55))
        self.canvas.create_image(0, 0, anchor='nw', image=self.dim)
        self.selection = None
        self.handles = []
        self.reveal_id = self.canvas.create_image(0, 0, anchor='nw')
        self.hint_bg = self.canvas.create_rectangle(0, 0, 0, 0, width=0, fill=TOOLBAR)
        self.hint = self.canvas.create_text(0, 0, anchor='nw', fill='white',
                                           text='左键拖动框选 · 右键 / Esc 取消')
        self.canvas.bind('<Motion>', self.follow_cursor)
        self.canvas.bind('<ButtonPress-1>', self.press)
        self.canvas.bind('<B1-Motion>', self.drag)
        self.canvas.bind('<ButtonRelease-1>', self.release)
        self.overlay.bind('<Button-3>', self.cancel)
        self.overlay.bind('<Escape>', self.cancel)
        position_window(self.overlay, self.desktop_x, self.desktop_y, width, height)
        x, y = cursor_pos()
        self.move_hint(x - self.desktop_x, y - self.desktop_y)
        self.overlay.lift()
        self.overlay.focus_force()
        self.overlay.grab_set()

    def follow_cursor(self, event):
        self.move_hint(event.x, event.y)

    def move_hint(self, x, y):
        sx, sy = x + self.desktop_x, y + self.desktop_y
        left, top, right, bottom = monitor_work_area((sx, sy, sx + 1, sy + 1))
        x1, y1, x2, y2 = self.canvas.bbox(self.hint)
        width, height = x2 - x1 + 18, y2 - y1 + 12
        px = sx + 18 if sx + 18 + width <= right else sx - width - 12
        py = sy + 22 if sy + 22 + height <= bottom else sy - height - 10
        px = max(left, min(px, right - width)) - self.desktop_x
        py = max(top, min(py, bottom - height)) - self.desktop_y
        self.canvas.coords(self.hint_bg, px, py, px + width, py + height)
        self.canvas.coords(self.hint, px + 9, py + 6)
        self.canvas.tag_raise(self.hint_bg)
        self.canvas.tag_raise(self.hint)

    def press(self, event):
        self.start = (event.x, event.y)
        if self.selection:
            self.canvas.delete(self.selection)
        self.canvas.itemconfigure(self.reveal_id, image='')
        self.selection = self.canvas.create_rectangle(event.x, event.y, event.x, event.y,
                                                       outline=SELECTION_BORDER, width=2)
        self.canvas.itemconfigure(self.hint, text='松手显示译文 · 右键 / Esc 取消')

    def drag(self, event):
        if self.selection:
            self.canvas.coords(self.selection, *self.start, event.x, event.y)
            self.drag_bounds = self.crop_bounds(event.x, event.y)
            if self.draw_timer is None:
                self.draw_timer = self.root.after(16, self.draw_selection)
        self.move_hint(event.x, event.y)

    def draw_selection(self):
        self.draw_timer = None
        x1, y1, x2, y2 = self.drag_bounds
        if x2 > x1 and y2 > y1:
            self.show_selection_image(self.screen.crop(self.drag_bounds), x1, y1)

    def show_selection_image(self, crop, x, y):
        self.reveal = ImageTk.PhotoImage(crop)
        self.canvas.coords(self.reveal_id, x, y)
        self.canvas.itemconfigure(self.reveal_id, image=self.reveal)

    def crop_bounds(self, x, y):
        x1, x2 = sorted((self.start[0], x))
        y1, y2 = sorted((self.start[1], y))
        width, height = self.screen.size
        return max(0, x1), max(0, y1), min(width, x2), min(height, y2)

    def release(self, event):
        if not self.selection:
            return
        bounds = self.crop_bounds(event.x, event.y)
        if bounds[2] - bounds[0] < MIN_SELECTION or bounds[3] - bounds[1] < MIN_SELECTION:
            self.canvas.itemconfigure(self.hint, text='左键拖动框选 · 右键 / Esc 取消')
            return
        for item in (self.hint, self.hint_bg):
            self.canvas.itemconfigure(item, state='hidden')
        self.bind_adjustment(self.canvas)
        self.canvas.configure(cursor='arrow')
        self.overlay.grab_release()
        self.translate_selection(bounds)

    def bind_adjustment(self, widget, move_handle=False):
        widget.bind('<Motion>', lambda event: self.adjustment_cursor(event, move_handle))
        widget.bind('<ButtonPress-1>', lambda event: self.begin_adjustment(event, move_handle))
        widget.bind('<B1-Motion>', self.drag_adjustment)
        widget.bind('<ButtonRelease-1>', self.finish_adjustment)

    def adjustment_mode(self, x, y):
        left, top, right, bottom = self.selection_bounds
        if not (left - RESIZE_MARGIN <= x <= right + RESIZE_MARGIN
                and top - RESIZE_MARGIN <= y <= bottom + RESIZE_MARGIN):
            return ''
        vertical = min(('n', 's'), key=lambda edge: abs(y - (top if edge == 'n' else bottom)))
        horizontal = min(('w', 'e'), key=lambda edge: abs(x - (left if edge == 'w' else right)))
        if min(abs(y - top), abs(y - bottom)) > RESIZE_MARGIN:
            vertical = ''
        if min(abs(x - left), abs(x - right)) > RESIZE_MARGIN:
            horizontal = ''
        return vertical + horizontal or 'move'

    def adjustment_cursor(self, event, move_handle):
        mode = 'move' if move_handle else self.adjustment_mode(event.x_root, event.y_root)
        cursor = RESIZE_CURSORS.get(mode, 'fleur' if mode == 'move' else 'arrow')
        event.widget.configure(cursor=cursor)

    def begin_adjustment(self, event, move_handle):
        if self.screen is None:
            return
        mode = 'move' if move_handle else self.adjustment_mode(event.x_root, event.y_root)
        if not mode:
            return
        self.adjustment = (mode, event.x_root, event.y_root, self.result.attributes('-alpha'))

    def adjusted_bounds(self, event):
        mode, start_x, start_y, _ = self.adjustment
        dx, dy = event.x_root - start_x, event.y_root - start_y
        left, top, right, bottom = self.selection_bounds
        left, right = left - self.desktop_x, right - self.desktop_x
        top, bottom = top - self.desktop_y, bottom - self.desktop_y
        width, height = self.screen.size
        if mode == 'move':
            dx, dy = max(-left, min(dx, width - right)), max(-top, min(dy, height - bottom))
            return left + dx, top + dy, right + dx, bottom + dy
        if 'w' in mode:
            left = max(0, min(left + dx, right - MIN_SELECTION))
        if 'e' in mode:
            right = min(width, max(right + dx, left + MIN_SELECTION))
        if 'n' in mode:
            top = max(0, min(top + dy, bottom - MIN_SELECTION))
        if 's' in mode:
            bottom = min(height, max(bottom + dy, top + MIN_SELECTION))
        return left, top, right, bottom

    def outline_selection(self, bounds):
        left, top, right, bottom = bounds
        self.canvas.coords(self.selection, left - 2, top - 2, right + 2, bottom + 2)
        if not self.handles:
            self.handles = [self.canvas.create_rectangle(0, 0, 0, 0, fill=SELECTION_BORDER, width=0)
                            for _ in range(4)]
        for handle, (x, y) in zip(self.handles, ((left, top), (right, top), (left, bottom), (right, bottom))):
            self.canvas.coords(handle, x - 3, y - 3, x + 3, y + 3)

    def drag_adjustment(self, event):
        if self.adjustment is None:
            return
        self.result.attributes('-alpha', 0.0)
        self.drag_bounds = self.adjusted_bounds(event)
        self.outline_selection(self.drag_bounds)
        if self.draw_timer is None:
            self.draw_timer = self.root.after(16, self.draw_selection)

    def finish_adjustment(self, event):
        if self.adjustment is None:
            return
        bounds = self.adjusted_bounds(event)
        opacity = self.adjustment[3]
        self.adjustment = None
        left, top, right, bottom = self.selection_bounds
        original = (left - self.desktop_x, top - self.desktop_y,
                    right - self.desktop_x, bottom - self.desktop_y)
        if bounds == original:
            self.refresh_selection(bounds)
            self.result.attributes('-alpha', opacity)
            if self.deferred_result is not None:
                self.present_result(*self.deferred_result)
                self.deferred_result = None
            self.start_pending()
            return
        self.translate_selection(bounds)

    def refresh_selection(self, bounds):
        if self.draw_timer is not None:
            self.root.after_cancel(self.draw_timer)
            self.draw_timer = None
        crop = self.screen.crop(bounds)
        self.show_selection_image(crop, bounds[0], bounds[1])
        self.outline_selection(bounds)
        return crop

    def translate_selection(self, bounds):
        crop = self.refresh_selection(bounds)
        x1, y1, x2, y2 = bounds
        location = (x1 + self.desktop_x, y1 + self.desktop_y, x2 + self.desktop_x, y2 + self.desktop_y)
        for window in (self.result, self.toolbar):
            if window:
                window.destroy()
        self.source_image = crop
        self.result_image = self.result_photo = None
        self.token += 1
        if self.job is not None:
            self.job.cancel()
        cloud = self.config.get('cloud', {})
        provider = None
        if cloud.get('enabled'):
            provider = getattr(self, 'session_cloud', None)
            if provider is None:
                endpoint = cloud_endpoint(cloud['url'])
                provider = (endpoint, cloud['model'], self.provider_key(endpoint, cloud['url']))
        self.pending_crop = crop, provider
        self.deferred_result = None
        self.open_result(location)
        self.overlay.focus_force()
        self.start_pending()

    def start_pending(self):
        if self.busy or self.adjustment is not None or self.pending_crop is None:
            return
        (crop, provider), self.pending_crop = self.pending_crop, None
        self.busy = True
        job = self.job = TranslationJob(provider)
        token = self.token
        def work():
            start = time.perf_counter()
            try:
                with job:
                    job.check()
                    value, kind = translate(crop), 'done'
                    job.check()
                report = {}
                render = paint(crop, value.get('replacements', []), report)
                value['image'] = render if ImageChops.difference(crop, render).getbbox() else None
                value['text_fallback'] = value['image'] is None
                value['placed'] = report.get('placed', 0)
                value['skipped'] = report.get('skipped', [])
            except TranslationCancelled:
                value, kind = None, 'cancelled'
            except Exception as e:
                value, kind = friendly_error(e), 'error'
            self.events.put((kind, (token, value, time.perf_counter() - start)))
        threading.Thread(target=work, daemon=True).start()

    def open_result(self, bounds):
        self.selection_bounds = bounds
        self.text_mode = False
        x, y, right, bottom = bounds
        left_edge, top_edge, right_edge, bottom_edge = monitor_work_area(bounds)
        selection_width, selection_height = right - x, bottom - y
        width, height = max(180, selection_width), max(82, selection_height)
        # Preserve the exact selection when it is large enough to display text.
        if width > selection_width:
            x = max(left_edge, min(x, right_edge - width))
        if height > selection_height:
            y = max(top_edge, min(y, bottom_edge - height))
        if self.overlay and (width > selection_width or height > selection_height):
            if bottom + height + 8 <= bottom_edge:
                y = bottom + 8
            elif bounds[1] - height - 8 >= top_edge:
                y = bounds[1] - height - 8
        self.result_location = x, y, width, height
        self.result = tk.Toplevel(self.root)
        self.result.withdraw()
        self.toolbar = tk.Toplevel(self.root)
        for window in (self.result, self.toolbar):
            window.overrideredirect(True)
            window.attributes('-topmost', True)
            window.bind('<Escape>', self.cancel)
            window.bind('<Button-3>', self.cancel)
        self.result.configure(background=TOOLBAR, highlightthickness=1,
                              highlightbackground=ACCENT, highlightcolor=ACCENT)
        self.image_view = tk.Label(self.result, background=TOOLBAR, borderwidth=0,
                                   highlightthickness=0, padx=0, pady=0)
        self.bind_adjustment(self.image_view)
        self.toolbar.configure(background=TOOLBAR, padx=6, pady=4)
        self.status = tk.StringVar(value='正在翻译…')
        status_label = tk.Label(self.toolbar, textvariable=self.status, width=28, anchor='w',
                                background=TOOLBAR, foreground='#c7eeea')
        status_label.pack(side='left', padx=(5, 2))
        self.bind_adjustment(status_label, move_handle=True)
        self.compare_button = tk.Button(self.toolbar, text='原文对照', command=self.flip_compare)
        self.compare_button.pack(side='left')
        self.copy_menu_button = tk.Menubutton(self.toolbar, text='复制 ▾', state='disabled')
        self.copy_menu = tk.Menu(self.copy_menu_button, tearoff=False)
        self.copy_menu_button.configure(menu=self.copy_menu)
        self.copy_menu_button.pack(side='left')
        for label, key in [('中文译文', 'translation'), ('原文', 'original'),
                           ('原文和译文', 'both'), ('公式 LaTeX', 'latex')]:
            self.copy_menu.add_command(label=label, command=lambda k=key: self.copy(k))
        self.copy_menu.add_separator()
        self.copy_menu.add_command(label='选取文字', command=self.toggle_text)
        close = tk.Button(self.toolbar, text='×', command=self.cancel)
        close.pack(side='left')
        for button in (self.compare_button, self.copy_menu_button, close):
            button.configure(background=TOOLBAR, foreground='white', activebackground='#30576a',
                             activeforeground='white', disabledforeground='#829aa7',
                             relief='flat', borderwidth=0, padx=10, pady=3)

        self.toolbar.update_idletasks()
        bar_w, bar_h = self.toolbar.winfo_reqwidth(), self.toolbar.winfo_reqheight()
        bar_x = max(left_edge, min(x, right_edge - bar_w))
        bar_y = min(y, bounds[1]) - bar_h - 6
        inset = 0
        if bar_y < top_edge:
            bar_y = max(y + height, bottom) + 6
            if bar_y + bar_h > bottom_edge:
                bar_y = y + 2
                inset = bar_h + 4
        self.result_inset = inset
        self.toolbar_location = bar_x, bar_y, bar_w, bar_h
        self.panes = tk.PanedWindow(self.result, orient='horizontal' if width >= 450 else 'vertical',
                                    sashwidth=3, background='#547787', borderwidth=0)
        self.frames, self.texts = {}, {}
        self.pane_titles = {}
        for key, title, color in [('original', '原文', SOURCE_GLASS),
                                  ('translation', '中文译文', TRANSLATION_GLASS)]:
            frame = tk.Frame(self.panes, background=color)
            self.pane_titles[key] = tk.Label(frame, text=title, background=color, foreground=MUTED,
                                             padx=12, pady=2, anchor='w')
            area = tk.Text(frame, wrap='word', font=('Microsoft YaHei UI', 11), width=1, height=1,
                           relief='flat', background=color, foreground=INK, insertbackground=INK,
                           selectbackground='#006e69', selectforeground='white', borderwidth=0,
                           highlightthickness=0, padx=12, pady=8, undo=True)
            area.pack(fill='both', expand=True)
            frame.bind('<Button-3>', self.cancel)
            self.frames[key], self.texts[key] = frame, area
            self.panes.add(frame, stretch='always', minsize=28)
        self.data = None
        self.toggle_compare(persist=False)
        position_window(self.toolbar, *self.toolbar_location)

    def flip_compare(self):
        self.compare.set(not self.compare.get())
        if self.result_image is not None:
            self.text_mode = False
        self.toggle_compare()

    def toggle_compare(self, persist=True):
        original = self.frames['original']
        if self.compare.get():
            if str(original) not in self.panes.panes():
                self.panes.add(original, before=self.frames['translation'], stretch='always', minsize=28)
        else:
            self.panes.forget(original)
        for key, title in self.pane_titles.items():
            if self.compare.get():
                title.pack(side='top', fill='x', before=self.texts[key])
            else:
                title.pack_forget()
        self.compare_button.configure(text='仅看译文' if self.compare.get() else '原文对照')
        if persist:
            self.config['compare'] = self.compare.get()
            save_config(self.config)
        if self.result_image is not None and not self.text_mode:
            self.show_images()

    def adjacent_text_location(self):
        x, y, right, bottom = self.selection_bounds
        left_edge, top, edge, floor = monitor_work_area(self.selection_bounds)
        bar_x, bar_y, bar_w, bar_h = self.toolbar_location
        gap = 10
        areas = [
            (right + gap, top, edge, floor),
            (left_edge, top, x - gap, floor),
            (left_edge, bottom + gap, edge, floor),
            (left_edge, top, edge, y - gap),
        ]
        for l, t, r, b in areas:
            width = min(r - l, max(300, min(580, right - x)))
            height = min(b - t, max(145, min(380, bottom - y)))
            if width < 200 or height < 100:
                continue
            px = max(l, min(x, r - width))
            py = max(t, min(y, b - height))
            if px < bar_x + bar_w and px + width > bar_x and py < bar_y + bar_h and py + height > bar_y:
                if bar_y + bar_h + gap + height <= b:
                    py = bar_y + bar_h + gap
                elif bar_y - gap - height >= t:
                    py = bar_y - gap - height
                else:
                    continue
            return px, py, width, height
        return None

    def reveal_result(self, outside_selection=False):
        separate = outside_selection and self.source_image is not None
        location = self.adjacent_text_location() if separate else self.result_location
        if location is None:
            # A full-screen selection may have no adjacent space. Keep the copy menu usable.
            self.result.withdraw()
            return
        self.image_view.pack_forget()
        self.result.configure(highlightthickness=1)
        self.result.attributes('-alpha', 1.0 if separate else RESULT_ALPHA)
        self.panes.pack(fill='both', expand=True, pady=(0 if separate else self.result_inset, 0))
        self.result.deiconify()
        position_window(self.result, *location)
        position_window(self.toolbar, *self.toolbar_location)
        self.toolbar.lift()
        self.result.focus_force()

    def show_result(self, value, elapsed):
        self.result_image = value.pop('image', None)
        self.data = value
        for key, area in self.texts.items():
            area.configure(state='normal')
            area.delete('1.0', 'end')
            area.insert('1.0', value[key])
        source_only = value.get('source_only')
        self.copy_menu_button.configure(state='normal')
        for index in (0, 2):
            self.copy_menu.entryconfigure(index, state='disabled' if source_only else 'normal')
        self.copy_menu.entryconfigure(3, state='normal' if value['latex'].strip() else 'disabled')
        self.copy_menu.entryconfigure(5, state='normal')
        if source_only:
            self.compare_button.configure(state='disabled')
            self.panes.forget(self.frames['translation'])
            if str(self.frames['original']) not in self.panes.panes():
                self.panes.add(self.frames['original'], stretch='always', minsize=28)
            self.pane_titles['original'].configure(text=value.get('message') or '原文', wraplength=350)
            title = self.pane_titles['original']
            title.pack(side='top', fill='x', before=self.texts['original'])
            self.texts['original'].configure(state='disabled')
        elif self.result_image is None and (value['translation'] != value['original'] or value['latex']):
            self.reveal_result(outside_selection=True)
        elif self.result_image is not None:
            self.show_images()
        if source_only:
            status = '原文可复制' if not value.get('message') else '无可用译文 · 原文可复制'
        elif value.get('placed'):
            status = f'贴回 {value["placed"]} 处'
            if value.get('partial') or value.get('skipped'):
                status = '部分' + status
        elif value.get('text_fallback'):
            status = '未贴回'
        else:
            status = '中文'
        if value.get('citations_left'):
            # Say why a few rows stayed English instead of looking like a failure.
            status += f' · {value["citations_left"]} 条文献原样'
        backend = '云端 · ' if value.get('backend') == 'cloud' else ''
        self.status.set(f'{backend}{status} · {elapsed:.1f} 秒')
        self.log_run(value, elapsed, 'done')

    @staticmethod
    def log_run(value, elapsed, outcome):
        """Keep the last decision trail; no screenshot or recognized pixels are stored."""
        try:
            WORK.mkdir(parents=True, exist_ok=True)
            entry = {
                'at': time.strftime('%Y-%m-%d %H:%M:%S'), 'outcome': outcome,
                'seconds': round(elapsed, 2), 'model': value.get('model'),
                'message': value.get('message'), 'timing': value.get('timing'),
                'diagnostics': value.get('diagnostics'),
                'placed': value.get('placed'), 'skipped': value.get('skipped'),
                'labels': [block['source'] for block in value.get('replacements', [])],
            }
            (WORK / 'last-run.json').write_text(
                json.dumps(entry, ensure_ascii=False, indent=2), encoding='utf-8')
        except OSError:
            pass

    def toggle_text(self):
        if self.result_image is None:
            self.reveal_result()
            key = 'original' if self.data and self.data.get('source_only') else 'translation'
            self.texts[key].focus_set()
            return
        self.text_mode = not self.text_mode
        if self.text_mode:
            self.reveal_result()
            self.texts['translation'].focus_set()
            self.copy_menu.entryconfigure(5, label='返回译图')
        else:
            self.show_images()

    def show_images(self):
        self.copy_menu.entryconfigure(5, label='选取文字')
        x, y, right, bottom = self.selection_bounds
        image = self.result_image
        _, _, bar_width, bar_height = self.toolbar_location
        toolbar_location = self.toolbar_location
        if self.compare.get():
            left, top, edge, floor = monitor_work_area(self.selection_bounds)
            gap = 8
            if x >= left and right <= edge and bottom + gap + image.height + bar_height + 6 <= floor:
                y = bottom + gap
            else:
                scale = min(1.0, (edge - left) / image.width,
                            max(1, (floor - top - bar_height - 20) // 2) / image.height)
                size = max(1, int(image.width * scale)), max(1, int(image.height * scale))
                stack = Image.new('RGB', (size[0], 2 * size[1] + gap), TOOLBAR)
                stack.paste(self.source_image.resize(size, Image.Resampling.LANCZOS), (0, 0))
                stack.paste(image.resize(size, Image.Resampling.LANCZOS), (0, size[1] + gap))
                image = stack
                x = max(left, min(x, edge - image.width))
                y = max(top, min(y, floor - image.height - bar_height - 6))
            toolbar_location = (max(left, min(x, edge - bar_width)),
                                y + image.height + 6, bar_width, bar_height)
        self.panes.pack_forget()
        self.result.configure(highlightthickness=0)
        self.result.attributes('-alpha', 1.0)
        self.result_photo = ImageTk.PhotoImage(image)
        self.image_view.configure(image=self.result_photo)
        self.image_view.pack(fill='both', expand=True)
        self.result.deiconify()
        position_window(self.result, x, y, *image.size)
        position_window(self.toolbar, *toolbar_location)
        self.toolbar.lift()
        self.result.focus_force()

    def copy(self, key):
        if self.data is None:
            return
        values = {k: t.get('1.0', 'end-1c') for k, t in self.texts.items()}
        text = (values['original'] + '\n\n' + values['translation'] if key == 'both'
                else self.data['latex'] if key == 'latex' else values[key])
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.status.set('已复制' + ('公式 LaTeX' if key == 'latex' else '文字'))

    def quit(self):
        self.cancel()
        for timer in (self.poll_timer, self.retry_timer):
            if timer is not None:
                self.root.after_cancel(timer)
        if self.native:
            self.native.stop()
        self.root.destroy()

    def run(self):
        if not self.duplicate:
            self.root.mainloop()


if __name__ == '__main__':
    App().run()

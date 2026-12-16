#!/usr/bin/env python3
# NXNative Windows Builder: a window for win/build_ipa_windows.py. Pick the game's NSP / XCI files (base, update, DLC) and prod.keys, press Build IPA.
# It runs the same pipeline as the command line (python win/build_ipa_windows.py <folder> -k <keys> --progress json) with the pipeline's defaults
# (app name, bundle ID org.nxnativewindows.<title ID>, language, frame-rate counter) and shows its JSON progress events.
# The pipeline packs every game file in one folder; when the picked files share their folder with other games' files, they are hard-linked (copied on another drive)
# into a folder of their own first. Start: double-click Build-IPA-GUI.bat in the repository root, or this file (pythonw).
import json, os, queue, re, shutil, signal, subprocess, sys, threading, time, tkinter as tk
from pathlib import Path
from tkinter import ttk, filedialog, messagebox

WIN = Path(__file__).resolve().parent
REPO = WIN.parent
sys.path.insert(0, str(WIN))
import library
STATE = Path(os.environ['LOCALAPPDATA']) / 'NXNative' if os.environ.get('LOCALAPPDATA') else WIN / 'build/gui'
SETTINGS = STATE / 'settings.json'
GAME_EXT = library.EXTENSIONS
LANGUAGES = ('Auto', 'en-US', 'en-GB', 'ja', 'fr', 'de', 'es', 'it', 'nl', 'pt', 'ru', 'ko', 'zh-Hans', 'zh-Hant')
PSO_TARGETS = ('Auto', '26.0', '27.0')

# ---- theme: black and pink ----
BG, CARD, FIELD, FIELD_HI, BORDER = '#09090c', '#131318', '#1b1b22', '#25252f', '#26262f'
TEXT, MUTED, FAINT = '#f6f4f8', '#a19eaf', '#5f5c6c'
PINK, PINK_HI, PINK_LO, PINK_DEEP = '#ff2e88', '#ff63a8', '#d81b6e', '#2a0d1d'
FOCUS_COLOR = PINK_HI
FOCUS_THICKNESS = 2
GRAD = ((0xff, 0x2e, 0x88), (0xe8, 0x1c, 0x78))       # the Build button: pink with a slight fall-off, no second hue
GRAD_HI = ((0xff, 0x4d, 0x9a), (0xf2, 0x2c, 0x86))
OK, BAD = '#46e0a0', '#ff5c7a'
FONT = 'Segoe UI Variable Text'
FONT_D = 'Segoe UI Variable Display'
MONO = 'Cascadia Mono'
STAGE_NAMES = {'rewrite': 'Rewriting game code', 'IPA pack': 'Packing the IPA', 'app build': 'Building the app'}


def console_python():
    """python.exe beside this pythonw.exe: the build's output must come through a pipe, and no console window opens (CREATE_NO_WINDOW)"""
    exe = Path(sys.executable)
    if exe.name.lower() == 'pythonw.exe' and (exe.parent / 'python.exe').exists(): return str(exe.parent / 'python.exe')
    return str(exe)


def load_settings():
    try: return json.loads((SETTINGS if SETTINGS.exists() else WIN / 'gui_settings.json').read_text(encoding='utf-8'))
    except (OSError, ValueError): return {}


def save_settings(d):
    try: library.save(SETTINGS, d)
    except OSError: pass


def title_id(files):
    return next((m.group(1).upper() for f in files if (m := re.search(r'\[([0-9A-Fa-f]{16})\]', Path(f).name))), None)


def dark_title_bar(win):
    """Windows 11: a dark caption on the window's black, with a pink border (DWM attributes); ignored elsewhere"""
    if os.name != 'nt': return
    try:
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        for attr, val in ((20, 1), (35, 0x000C0909), (34, 0x00882EFF), (36, 0x00F8F4F6)):   # dark mode, caption #09090c, border #ff2e88, caption text (BGR)
            v = ctypes.c_int(val); ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(v), ctypes.sizeof(v))
    except Exception: pass


def enable_file_drop(win, callback):
    """Enable native Windows Explorer drag-and-drop (WM_DROPFILES) via ctypes with no third-party packages."""
    if os.name != 'nt': return
    try:
        import ctypes
        from ctypes import wintypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        GWLP_WNDPROC = -4
        WM_DROPFILES = 0x0233
        LRESULT = ctypes.c_ssize_t
        WPARAM = ctypes.c_size_t
        LPARAM = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)

        set_wl = getattr(user32, 'SetWindowLongPtrW', user32.SetWindowLongW)
        set_wl.restype = ctypes.c_ssize_t
        set_wl.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        call_wp = user32.CallWindowProcW
        call_wp.restype = LRESULT
        call_wp.argtypes = [ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
        shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
        shell32.DragQueryFileW.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
        shell32.DragQueryFileW.restype = wintypes.UINT
        shell32.DragFinish.argtypes = [ctypes.c_void_p]

        old_proc = [0]
        def _wndproc(h, msg, wp, lp):
            if msg == WM_DROPFILES:
                hdrop = ctypes.c_void_p(wp)
                n = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                paths = []
                for i in range(n):
                    sz = shell32.DragQueryFileW(hdrop, i, None, 0)
                    buf = ctypes.create_unicode_buffer(sz + 1)
                    shell32.DragQueryFileW(hdrop, i, buf, sz + 1)
                    paths.append(buf.value)
                shell32.DragFinish(hdrop)
                if paths: win.after(0, lambda ps=paths: callback(ps))
                return 0
            return call_wp(old_proc[0], h, msg, wp, lp)

        cb = WNDPROC(_wndproc)
        win._nxw_drop_cb = cb   # keep reference alive for window lifetime
        old_proc[0] = set_wl(hwnd, GWLP_WNDPROC, ctypes.cast(cb, ctypes.c_void_p).value)
        shell32.DragAcceptFiles(hwnd, True)
    except Exception:
        pass


def build_cli_args(folder, keys='', is_nup=False, out='', split=False, iml=True,
                   app_name='', lang='Auto', bundle_id='', show_fps=True, icon='',
                   mods_dir='', pso_ios_min='Auto', clean_obj=False):
    """Build the argv list for win/build_ipa_windows.py from GUI options (pure helper for tests & GUI)."""
    cmd = [console_python(), '-u', str(WIN / 'build_ipa_windows.py'), str(folder), '--progress', 'json']
    if keys and not is_nup: cmd += ['-k', str(keys)]
    if out: cmd += ['-o', str(out)]
    if split: cmd += ['--romfs', 'separate']
    cmd += ['--entitlements' if iml else '--no-entitlements']
    if app_name.strip(): cmd += ['--app-name', app_name.strip()]
    if lang and lang != 'Auto': cmd += ['-l', lang]
    if bundle_id.strip(): cmd += ['--bundle-id', bundle_id.strip()]
    cmd += ['--show-fps' if show_fps else '--no-show-fps']
    if icon.strip(): cmd += ['--icon', icon.strip()]
    if mods_dir.strip(): cmd += ['--mods', mods_dir.strip()]
    if pso_ios_min and pso_ios_min != 'Auto': cmd += ['--pso-ios-min', pso_ios_min]
    if clean_obj: cmd += ['--clean-obj']
    return cmd


def parse_capture_ipa(msg):
    """Extract (ipa_path, device_folder, dest_dir) from win/build_ipa_windows.py's device_capture message, or None."""
    m = re.search(r'Sideload\s+(.+?-capture\.ipa)\s+and run', msg)
    if not m: return None
    ipa = m.group(1).strip()
    m2 = re.search(r'Copy\s+"([^"]+)"\s+to\s+(.+?)\.\s*3\)', msg)
    return ipa, (m2.group(1) if m2 else ''), (m2.group(2).strip() if m2 else '')


def mix(a, b, t): return '#%02x%02x%02x' % tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))
def human(n): return f'{n / 2**30:.2f} GB' if n >= 2**30 else f'{n / 2**20:.0f} MB'


def duration(seconds):
    if seconds is None: return '—'
    return f'{int(seconds) // 60}:{int(seconds) % 60:02d}'


def focus_style(bg=BG, thickness=FOCUS_THICKNESS):
    return dict(highlightthickness=thickness, highlightbackground=bg, highlightcolor=FOCUS_COLOR)


def rounded(c, x1, y1, x2, y2, r, **kw):
    r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return c.create_polygon(pts, smooth=True, **kw)


# ---- widgets ----
class Surface(tk.Canvas):
    """A rounded card: the canvas draws the card, self.body (a Frame) holds the content and sets the card's height"""
    def __init__(self, master, pad=18, radius=16, fill=CARD, outline=BORDER, bg=BG):
        super().__init__(master, bg=bg, highlightthickness=0, bd=0, height=10, takefocus=0)
        self.pad, self.radius, self.fill, self.outline, self.outline_width = pad, radius, fill, outline, 1
        self.body = tk.Frame(self, bg=fill)
        self.win = self.create_window(pad, pad, window=self.body, anchor='nw')
        self.bind('<Configure>', self._layout); self.body.bind('<Configure>', self._fit)

    def _layout(self, e=None):
        w, h = self.winfo_width(), self.winfo_height()
        self.delete('card'); self.itemconfigure(self.win, width=max(1, w - 2 * self.pad))
        ow = getattr(self, 'outline_width', 1)
        ins = 2 if ow > 1 else 1
        rounded(self, ins, ins, w - ins, h - ins, self.radius, fill=self.fill, outline=self.outline, width=ow, tags='card'); self.tag_lower('card')

    def _fit(self, e=None):   # the card's height follows its content's requested height (the content of a too-short canvas is unmapped and reports no size)
        if not self.winfo_exists() or not self.body.winfo_exists():
            return
        self.body.update_idletasks()
        if not self.winfo_exists() or not self.body.winfo_exists():
            return
        h = self.body.winfo_reqheight() + 2 * self.pad
        if int(float(self['height'])) != h: self.configure(height=h)

    @staticmethod
    def fit_all(w):
        if not w.winfo_exists():
            return
        for c in list(w.winfo_children()):
            if not c.winfo_exists():
                continue
            Surface.fit_all(c)
            if c.winfo_exists() and isinstance(c, Surface): c._fit()


def _bind_activate(widget):
    """Ensure Enter activates ttk buttons/radios in addition to Space."""
    widget.bind('<Return>', lambda e: (widget.invoke(), 'break')[1])
    widget.bind('<KP_Enter>', lambda e: (widget.invoke(), 'break')[1])


class Link(ttk.Button):
    _styles = set()

    def __init__(self, master, text, command, color=PINK, bg=CARD, size=9, weight='bold'):
        self._color, self._bg, self._size, self._weight = color, bg, size, weight
        style = self._style_for(master, color, bg, size, weight)
        super().__init__(master, text=text, command=command, style=style, cursor='hand2', takefocus=True)
        _bind_activate(self)

    @classmethod
    def _style_for(cls, master, color, bg, size, weight='bold'):
        key = f'L_{color.lstrip("#")}_{bg.lstrip("#")}_{size}_{weight}.Link.TButton'
        if key not in cls._styles:
            st = ttk.Style(master)
            font_style = 'bold underline' if weight == 'bold' else 'underline'
            st.configure(key, foreground=color, background=bg, bordercolor=bg, lightcolor=bg, darkcolor=bg,
                         font=(FONT, size, font_style), relief='flat', borderwidth=1, padding=(6, 4),
                         focuscolor=FOCUS_COLOR, focusthickness=FOCUS_THICKNESS)
            st.map(key,
                   foreground=[('active', PINK_HI), ('pressed', PINK_HI), ('focus', PINK_HI)],
                   background=[('active', bg), ('pressed', bg), ('focus', bg)],
                   bordercolor=[('focus', FOCUS_COLOR), ('!focus', bg)])
            cls._styles.add(key)
        return key

    def configure(self, cnf=None, **kw):
        fg = kw.pop('fg', kw.pop('foreground', None))
        if isinstance(cnf, dict):
            cnf = dict(cnf)
            fg = cnf.pop('fg', cnf.pop('foreground', fg))
        if fg is not None:
            self._color = fg
            kw['style'] = self._style_for(self, self._color, self._bg, self._size, self._weight)
        return super().configure(cnf, **kw) if cnf is not None else super().configure(**kw)

    config = configure


class Ghost(ttk.Button):
    """A compact styled outline button backed by native ttk.Button"""
    def __init__(self, master, text, command, bg=CARD, height=32):
        self.command = command
        pad_y = max(3, (height - 20) // 2)
        super().__init__(master, text=text, command=command, style='Ghost.TButton', cursor='hand2', takefocus=True)
        if pad_y != 6:
            st = ttk.Style(master)
            key = f'Ghost{height}.Ghost.TButton'
            st.configure(key, padding=(14, pad_y))
            super().configure(style=key)
        _bind_activate(self)


class Badge(tk.Canvas):
    def __init__(self, master, text, bg=CARD, size=34, fill=PINK_DEEP, fg=PINK):
        super().__init__(master, width=size, height=size, bg=bg, highlightthickness=0, takefocus=0)
        rounded(self, 1, 1, size - 1, size - 1, 10, fill=fill, outline='')
        self.create_text(size // 2, size // 2, text=text, fill=fg, font=(FONT_D, 8 if len(text) > 2 else 10, 'bold'))


class Choice(ttk.Radiobutton):
    """A selectable radio tile backed by native ttk.Radiobutton"""
    def __init__(self, master, title, sub, command, variable=None, value=None):
        self._var = variable
        self._val = value
        self._selected = False
        kw = dict(text=f'{title}\n{sub}', command=command, style='Choice.TRadiobutton', cursor='hand2', takefocus=True)
        if variable is not None:
            kw['variable'] = variable
            kw['value'] = value
        super().__init__(master, **kw)
        _bind_activate(self)
        self.bind('<Left>', lambda e: self._step(-1))
        self.bind('<Up>', lambda e: self._step(-1))
        self.bind('<Right>', lambda e: self._step(1))
        self.bind('<Down>', lambda e: self._step(1))
        self.select(False)

    def _step(self, delta):
        siblings = [w for w in self.master.winfo_children() if isinstance(w, Choice) and w._var is self._var]
        if len(siblings) < 2:
            return None
        target = siblings[(siblings.index(self) + delta) % len(siblings)]
        target.focus_set()
        target.invoke()
        return 'break'

    def select(self, on):
        self._selected = bool(on)
        if self._var is not None and on:
            self._var.set(self._val)
        self.configure(style='Selected.Choice.TRadiobutton' if on else 'Choice.TRadiobutton')


class BuildButton(ttk.Frame):
    """The main action: a native ttk.Button for ready/done/disabled and a ttk.Progressbar + label while running"""
    H = 58
    def __init__(self, master, command):
        super().__init__(master, style='Bg.TFrame')
        self.command, self._mode, self.frac, self.label, self.sub = command, 'ready', 0.0, 'Build IPA', ''
        self.button = ttk.Button(self, text=self.label, command=self._invoke, style='Primary.TButton', cursor='hand2', takefocus=True)
        _bind_activate(self.button)

        self.progress_frame = ttk.Frame(self, style='Field.TFrame', padding=(16, 10))
        hdr = ttk.Frame(self.progress_frame, style='Field.TFrame')
        hdr.pack(fill='x', pady=(0, 6))
        self.progress_lbl = ttk.Label(hdr, text='', style='Progress.TLabel', anchor='w')
        self.progress_lbl.pack(side='left', fill='x', expand=True)
        self.pct_lbl = ttk.Label(hdr, text='0%', style='ProgressPct.TLabel', anchor='e')
        self.pct_lbl.pack(side='right')
        self.progress = ttk.Progressbar(self.progress_frame, orient='horizontal', mode='determinate',
                                        maximum=100.0, value=0.0, style='Pink.Horizontal.TProgressbar')
        self.progress.pack(fill='x')
        self.set('ready', 'Build IPA')

    def _invoke(self):
        if self._mode in ('ready', 'done'):
            self.command()

    def set(self, state, label=None, frac=None, sub=None):
        self._mode = state
        if label is not None: self.label = label
        if frac is not None: self.frac = max(0.0, min(1.0, frac))
        if sub is not None: self.sub = sub
        if state == 'running':
            self.button.pack_forget()
            self.progress_lbl.configure(text=self.label)
            self.pct_lbl.configure(text=f'{int(self.frac * 100)}%')
            self.progress.configure(value=self.frac * 100.0)
            if not self.progress_frame.winfo_ismapped():
                self.progress_frame.pack(fill='x')
            return
        self.progress_frame.pack_forget()
        self.button.configure(text=self.label, cursor='hand2' if state in ('ready', 'done') else 'arrow')
        if state == 'disabled':
            self.button.state(['disabled'])
        else:
            self.button.state(['!disabled'])
        if not self.button.winfo_ismapped():
            self.button.pack(fill='x')


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title('NXNative for Windows'); self.configure(bg=BG)
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w0, h0 = min(860, max(640, sw - 60)), min(920, max(540, sh - 100))
        self.geometry(f'{w0}x{h0}'); self.minsize(640, 480)
        self.s = load_settings()
        self.library = library.Library(STATE / 'library.json')
        self.running_queue = self.queued_job = self.maintenance = self.staging = self.cancelled = False
        self.current = self.browser = None
        self.stages = []
        self.files = [f for f in self.s.get('files', []) if Path(f).exists()]
        self.keys = self.s.get('keys', '') if Path(self.s.get('keys', '') or '.').is_file() else ''
        self.out = ''
        self.app_name_var = tk.StringVar(value=self.s.get('app_name', ''))
        self.lang_var = tk.StringVar(value=self.s.get('lang', 'Auto'))
        self.bundle_id_var = tk.StringVar(value=self.s.get('bundle_id', ''))
        self.show_fps_var = tk.BooleanVar(value=bool(self.s.get('show_fps', True)))
        self.icon_var = tk.StringVar(value=self.s.get('icon', ''))
        self.mods_var = tk.StringVar(value=self.s.get('mods_dir', ''))
        self.pso_min_var = tk.StringVar(value=self.s.get('pso_ios_min', 'Auto'))
        self.clean_obj_var = tk.BooleanVar(value=False)
        self.mods_enabled_var = tk.BooleanVar(value=self.s.get('mods_enabled', True))
        self.achievements_var = tk.BooleanVar(value=self.s.get('achievements', True))
        self.adv_open = False
        self.doctor_results = []
        self._doctor_win = None
        self._doctor_box = None
        self.proc, self.q, self.out_ipa, self.cap_info, self.started, self.n, self.details = None, queue.Queue(), None, None, 0, 1, False
        self._ttk(); self._build(); self._toggle_details(); self._intro(); self._refresh()
        if self.files and (game := self.library.games.get(library.key(self.files))): self._load_game(game)
        self.after(500, self._tick)
        if self.s.get('check_updates', True): self.after(2400, lambda: self._updates(True))
        threading.Thread(target=self._doctor, daemon=True).start()
        self.after(100, self._pump)
        self.after(60, lambda: (dark_title_bar(self), enable_file_drop(self, self._on_drop)))
        self.protocol('WM_DELETE_WINDOW', self._close)

    def _ttk(self):
        st = ttk.Style(self); st.theme_use('clam')
        st.configure('Bg.TFrame', background=BG)
        st.configure('Field.TFrame', background=FIELD)
        st.configure('Progress.TLabel', background=FIELD, foreground='#ffffff', font=(FONT, 10, 'bold'))
        st.configure('ProgressPct.TLabel', background=FIELD, foreground='#ffffff', font=(FONT_D, 11, 'bold'))
        st.configure('Dark.Vertical.TScrollbar', background=FIELD_HI, troughcolor=BG, bordercolor=BG, arrowcolor=FAINT, lightcolor=FIELD_HI, darkcolor=FIELD_HI, gripcount=0)
        st.configure('Dark.TCombobox', fieldbackground=FIELD, background=FIELD_HI, foreground=TEXT, arrowcolor=MUTED, bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER, focuscolor=FOCUS_COLOR)
        st.map('Dark.TCombobox',
               fieldbackground=[('readonly', FIELD)], foreground=[('readonly', TEXT)],
               selectbackground=[('readonly', FIELD)], selectforeground=[('readonly', TEXT)],
               bordercolor=[('focus', FOCUS_COLOR), ('!focus', BORDER)],
               lightcolor=[('focus', FOCUS_COLOR)], darkcolor=[('focus', FOCUS_COLOR)])

        st.configure('Link.TButton', foreground=PINK, background=CARD, bordercolor=CARD, lightcolor=CARD, darkcolor=CARD,
                     font=(FONT, 9, 'bold underline'), relief='flat', borderwidth=1, padding=(6, 4), focuscolor=FOCUS_COLOR, focusthickness=FOCUS_THICKNESS)
        st.map('Link.TButton',
               foreground=[('active', PINK_HI), ('pressed', PINK_HI), ('focus', PINK_HI)],
               bordercolor=[('focus', FOCUS_COLOR)])

        st.configure('Ghost.TButton', background=FIELD, foreground=TEXT, bordercolor=BORDER, lightcolor=FIELD, darkcolor=FIELD,
                     font=(FONT, 9, 'bold'), relief='solid', borderwidth=1, padding=(14, 6), focuscolor=FOCUS_COLOR, focusthickness=FOCUS_THICKNESS)
        st.map('Ghost.TButton',
               background=[('active', FIELD_HI), ('pressed', FIELD_HI)],
               foreground=[('active', TEXT), ('disabled', FAINT)],
               bordercolor=[('focus', FOCUS_COLOR), ('active', PINK), ('!focus', BORDER)])

        st.configure('Primary.TButton', background=PINK, foreground='#ffffff', bordercolor=PINK, lightcolor=PINK, darkcolor=PINK_LO,
                     font=(FONT_D, 13, 'bold'), relief='solid', borderwidth=2, padding=(16, 13), focuscolor='#ffffff', focusthickness=FOCUS_THICKNESS)
        st.map('Primary.TButton',
               background=[('disabled', FIELD), ('pressed', PINK_LO), ('active', PINK_HI)],
               foreground=[('disabled', FAINT), ('!disabled', '#ffffff')],
               bordercolor=[('focus', '#ffffff'), ('disabled', BORDER), ('active', PINK_HI), ('!focus', PINK)])

        st.configure('DialogPrimary.TButton', background=PINK_LO, foreground=TEXT, bordercolor=PINK_LO, lightcolor=PINK_LO, darkcolor=PINK_LO,
                     font=(FONT, 10, 'bold'), relief='solid', borderwidth=1, padding=(14, 6), focuscolor='#ffffff', focusthickness=FOCUS_THICKNESS)
        st.map('DialogPrimary.TButton',
               background=[('active', PINK), ('pressed', PINK)],
               bordercolor=[('focus', '#ffffff'), ('active', PINK), ('!focus', PINK_LO)])

        st.configure('Pill.TButton', background=CARD, foreground=MUTED, bordercolor=BORDER, lightcolor=CARD, darkcolor=CARD,
                     font=(FONT, 9, 'bold'), relief='solid', borderwidth=1, padding=(12, 5), focuscolor=FOCUS_COLOR, focusthickness=FOCUS_THICKNESS)
        st.map('Pill.TButton',
               background=[('active', FIELD), ('pressed', FIELD)],
               bordercolor=[('focus', FOCUS_COLOR), ('active', PINK), ('!focus', BORDER)])
        st.configure('Ok.Pill.TButton', foreground=OK)
        st.configure('Bad.Pill.TButton', foreground=BAD)

        st.configure('Drop.TButton', background='#16161c', foreground=TEXT, bordercolor='#3a3a48', lightcolor='#16161c', darkcolor='#16161c',
                     font=(FONT, 10, 'bold'), relief='solid', borderwidth=2, padding=(18, 22), anchor='center', justify='center',
                     focuscolor=FOCUS_COLOR, focusthickness=FOCUS_THICKNESS)
        st.map('Drop.TButton',
               background=[('active', FIELD), ('pressed', FIELD_HI)],
               bordercolor=[('focus', FOCUS_COLOR), ('active', PINK), ('!focus', '#3a3a48')])

        st.configure('Remove.TButton', background=FIELD, foreground=MUTED, bordercolor=BORDER, lightcolor=FIELD, darkcolor=FIELD,
                     font=(FONT, 9, 'bold'), relief='solid', borderwidth=1, padding=(8, 4), focuscolor=FOCUS_COLOR, focusthickness=FOCUS_THICKNESS)
        st.map('Remove.TButton',
               background=[('active', FIELD_HI), ('pressed', FIELD_HI)],
               foreground=[('active', BAD), ('focus', BAD), ('!focus', MUTED)],
               bordercolor=[('focus', FOCUS_COLOR), ('active', BAD), ('!focus', BORDER)])

        choice_layout = [('Radiobutton.border', {'sticky': 'nswe', 'border': '1', 'children': [
            ('Radiobutton.padding', {'sticky': 'nswe', 'children': [
                ('Radiobutton.indicator', {'side': 'left', 'sticky': 'n'}),
                ('Radiobutton.focus', {'side': 'left', 'sticky': 'nswe', 'children': [
                    ('Radiobutton.label', {'sticky': 'nswe'})]})]})]})]
        st.layout('Choice.TRadiobutton', choice_layout)
        st.configure('Choice.TRadiobutton', background=FIELD, foreground=TEXT, bordercolor=BORDER, lightcolor=FIELD, darkcolor=FIELD,
                     indicatorcolor=FIELD_HI, font=(FONT, 9), relief='solid', borderwidth=2, padding=(12, 10),
                     wraplength=290, justify='left', anchor='nw', focuscolor=FOCUS_COLOR, focusthickness=FOCUS_THICKNESS)
        st.map('Choice.TRadiobutton',
               background=[('active', FIELD_HI), ('pressed', FIELD_HI)],
               indicatorcolor=[('selected', PINK), ('active', PINK_HI)],
               bordercolor=[('focus', FOCUS_COLOR), ('selected', PINK), ('active', PINK_HI), ('!focus', BORDER)])
        st.layout('Selected.Choice.TRadiobutton', choice_layout)
        st.configure('Selected.Choice.TRadiobutton', background=FIELD, foreground=TEXT, bordercolor=PINK, lightcolor=FIELD, darkcolor=FIELD,
                     indicatorcolor=PINK, font=(FONT, 9), relief='solid', borderwidth=2, padding=(12, 10),
                     wraplength=290, justify='left', anchor='nw', focuscolor='#ffffff', focusthickness=FOCUS_THICKNESS)
        st.map('Selected.Choice.TRadiobutton',
               background=[('active', FIELD_HI), ('pressed', FIELD_HI)],
               indicatorcolor=[('selected', PINK), ('active', PINK_HI)],
               bordercolor=[('focus', '#ffffff'), ('!focus', PINK)])

        st.configure('Pink.Horizontal.TProgressbar', troughcolor=CARD, background=PINK, bordercolor=BORDER,
                     lightcolor=PINK_HI, darkcolor=PINK_LO, thickness=14)
        self.option_add('*TCombobox*Listbox.background', FIELD)
        self.option_add('*TCombobox*Listbox.foreground', TEXT)
        self.option_add('*TCombobox*Listbox.selectBackground', PINK_LO)
        self.option_add('*TCombobox*Listbox.selectForeground', '#ffffff')

    # ---- layout ----
    def _build(self):
        outer = tk.Frame(self, bg=BG); outer.pack(fill='both', expand=True)
        self._canvas = tk.Canvas(outer, bg=BG, highlightthickness=0, bd=0, takefocus=0)
        self._sb = ttk.Scrollbar(outer, orient='vertical', command=self._canvas.yview, style='Dark.Vertical.TScrollbar')
        self._canvas.configure(yscrollcommand=self._sb.set)
        self._sb.pack(side='right', fill='y')
        self._canvas.pack(side='left', fill='both', expand=True)

        inner = tk.Frame(self._canvas, bg=BG)
        self._canvas_win = self._canvas.create_window((0, 0), window=inner, anchor='nw')
        wrap = tk.Frame(inner, bg=BG); wrap.pack(fill='both', expand=True, padx=24, pady=(18, 22))
        self._inner = inner

        def _on_canvas_cfg(e):
            self._canvas.itemconfigure(self._canvas_win, width=max(1, e.width))
            self._sync_scroll()

        def _on_wheel(e):
            if e.widget.winfo_toplevel() != self or (hasattr(self, 'log') and e.widget is self.log):
                return
            if self._canvas.yview() == (0.0, 1.0):
                return
            delta = -1 * int(e.delta / 120) if e.delta else 0
            if delta:
                self._canvas.yview_scroll(delta, 'units')

        def _on_page_scroll(e, direction):
            if e.widget.winfo_toplevel() != self:
                return None
            if isinstance(e.widget, (tk.Text, tk.Listbox, ttk.Treeview, ttk.Combobox)):
                return None
            if self._canvas.yview() == (0.0, 1.0):
                return None
            self._canvas.yview_scroll(direction, 'pages')
            return 'break'

        self._canvas.bind('<Configure>', _on_canvas_cfg)
        inner.bind('<Configure>', lambda e: self._sync_scroll())
        self.bind_all('<MouseWheel>', _on_wheel)
        self.bind_all('<Prior>', lambda e: _on_page_scroll(e, -1))
        self.bind_all('<Next>', lambda e: _on_page_scroll(e, 1))
        self.bind_all('<FocusIn>', lambda e: self._scroll_into_view(e.widget))

        hdr = tk.Frame(wrap, bg=BG); hdr.pack(fill='x', pady=(0, 18))
        logo = tk.Canvas(hdr, width=46, height=46, bg=BG, highlightthickness=0, takefocus=0); logo.pack(side='left')
        rounded(logo, 1, 1, 45, 45, 12, fill=PINK_DEEP, outline=PINK, width=1)   # a flat monogram tile
        logo.create_text(23, 23, text='NX', fill=PINK, font=(FONT_D, 15, 'bold'))
        tt = tk.Frame(hdr, bg=BG); tt.pack(side='left', padx=14)
        tk.Label(tt, text='NXNative', bg=BG, fg=TEXT, font=(FONT_D, 20, 'bold')).pack(anchor='w')
        tk.Label(tt, text='Native iPhone & iPad builds, made on Windows', bg=BG, fg=MUTED, font=(FONT, 10)).pack(anchor='w')
        self.pill = ttk.Button(hdr, text='● Checking tools…', command=self._open_doctor, style='Pill.TButton', cursor='hand2', takefocus=True)
        _bind_activate(self.pill)
        self.pill.pack(side='right')
        self._pill('Checking tools…', FAINT)
        nav = tk.Frame(wrap, bg=BG)
        nav.pack(fill='x', pady=(0, 10))
        Link(nav, 'Library', lambda: self._browse('Library'), bg=BG, size=10).pack(side='left')
        self.queue_link = Link(nav, 'Queue', lambda: self._browse('Queue'), bg=BG, size=10)
        self.queue_link.pack(side='left', padx=16)
        Link(nav, 'History', lambda: self._browse('History'), bg=BG, size=10).pack(side='left')
        Link(nav, 'Cache', self._cache, bg=BG, color=MUTED).pack(side='right')
        self.update_link = Link(nav, 'Updates', self._updates, bg=BG, color=MUTED)
        self.update_link.pack(side='right', padx=16)
        self.live = tk.Label(wrap, text='', bg=BG, fg=PINK_HI, font=(FONT, 10, 'bold'), anchor='w')
        self.live.pack(fill='x')

        # 1. game files
        self.c1 = Surface(wrap); self.c1.pack(fill='x', pady=(0, 12))
        b = self.c1.body
        top = tk.Frame(b, bg=CARD); top.pack(fill='x')
        more_slot = tk.Frame(top, bg=CARD); more_slot.pack(side='right')
        self.more = tk.Frame(more_slot, bg=CARD); self.more.pack(side='right')
        Link(self.more, 'Add files', self._add_files).pack(side='left', padx=(0, 4))
        Link(self.more, 'Choose folder', self._add_folder).pack(side='left')
        self._step(top, '1', 'Game files', 'Base game, plus its update and DLC if you have them')
        self.files_box = tk.Frame(b, bg=CARD); self.files_box.pack(fill='x', pady=(14, 0))
        self.drop = ttk.Button(
            self.files_box,
            text='+\nDrop or click to choose your NSP / XCI / NUP files\nNSZ, XCZ, Switch 2 NUP, prod.keys, or folders work too',
            command=self._add_files, style='Drop.TButton', cursor='hand2', takefocus=True,
        )
        _bind_activate(self.drop)
        self.rows = tk.Frame(self.files_box, bg=CARD)
        actions = tk.Frame(b, bg=CARD)
        actions.pack(fill='x', pady=(10, 0))
        Link(actions, 'New game', self._new_game, color=MUTED).pack(side='left')
        Link(actions, 'Save to library', self._remember).pack(side='right')
        Link(actions, 'Add to queue', lambda: self._remember(True)).pack(side='right', padx=18)

        # 2. prod.keys
        self.c2 = Surface(wrap); self.c2.pack(fill='x', pady=(0, 12))
        top = tk.Frame(self.c2.body, bg=CARD); top.pack(fill='x')
        self._step(top, '2', 'prod.keys', 'The keys dumped from your own Switch')
        Ghost(top, 'Browse', self._pick_keys).pack(side='right')
        self.key_row = tk.Frame(self.c2.body, bg=CARD); self.key_row.pack(fill='x', pady=(14, 0))

        # 3. package: one IPA, or a small app IPA plus a data folder
        self.c3 = Surface(wrap); self.c3.pack(fill='x', pady=(0, 16))
        top = tk.Frame(self.c3.body, bg=CARD); top.pack(fill='x')
        self._step(top, '3', 'Package', 'How the game reaches your iPhone or iPad')
        tiles = tk.Frame(self.c3.body, bg=CARD); tiles.pack(fill='x', pady=(14, 0))
        tiles.columnconfigure(0, weight=1, uniform='t'); tiles.columnconfigure(1, weight=1, uniform='t')
        self.split = bool(self.s.get('split', False))
        self.split_var = tk.BooleanVar(value=self.split)
        self.tiles = [Choice(tiles, 'Single IPA', 'Everything in one file. Simplest to install.', lambda: self._set_split(False), variable=self.split_var, value=False),
                      Choice(tiles, 'App + data folder', 'Small IPA that signs in seconds. Copy the data into the app once.', lambda: self._set_split(True), variable=self.split_var, value=True)]
        self.tiles[0].grid(row=0, column=0, sticky='nsew', padx=(0, 6)); self.tiles[1].grid(row=0, column=1, sticky='nsew', padx=(6, 0))
        # Increased Memory Limit: the app asks for it in its own signature; SideStore / SideInstaller keeps it when the App ID allows it
        tk.Label(self.c3.body, text='Increased Memory Limit', bg=CARD, fg=TEXT, font=(FONT, 10, 'bold'), anchor='w').pack(fill='x', pady=(16, 0))
        tiles2 = tk.Frame(self.c3.body, bg=CARD); tiles2.pack(fill='x', pady=(8, 0))
        tiles2.columnconfigure(0, weight=1, uniform='t'); tiles2.columnconfigure(1, weight=1, uniform='t')
        self.iml = bool(self.s.get('iml', True))
        self.iml_var = tk.BooleanVar(value=self.iml)
        self.iml_tiles = [Choice(tiles2, 'On', 'More memory for big games (TotK). Needs the capability on in SideStore / SideInstaller.', lambda: self._set_iml(True), variable=self.iml_var, value=True),
                          Choice(tiles2, 'Off', 'Plain app, no entitlement. For signers that refuse it.', lambda: self._set_iml(False), variable=self.iml_var, value=False)]
        self.iml_tiles[0].grid(row=0, column=0, sticky='nsew', padx=(0, 6)); self.iml_tiles[1].grid(row=0, column=1, sticky='nsew', padx=(6, 0))
        out = tk.Frame(self.c3.body, bg=CARD); out.pack(fill='x', pady=(12, 0))
        self.out_lbl = tk.Label(out, text='', bg=CARD, fg=MUTED, font=(FONT, 9), anchor='w'); self.out_lbl.pack(side='left')
        self.out_link = Link(out, 'Change', self._pick_out); self.out_link.pack(side='left', padx=8)
        self.out_reset = Link(out, 'Reset', self._reset_out, color=MUTED)
        self.adv_link = Link(out, 'Advanced options ▸', self._toggle_adv, color=MUTED); self.adv_link.pack(side='right')

        # collapsible advanced options inside step 03
        self.adv = tk.Frame(self.c3.body, bg=CARD)
        self._build_advanced(self.adv)

        # build
        self.btn = BuildButton(wrap, self._start); self.btn.pack(fill='x')
        under = tk.Frame(wrap, bg=BG); under.pack(fill='x', pady=(10, 0), padx=4)
        self.status = tk.Label(under, text='', bg=BG, fg=MUTED, font=(FONT, 9), anchor='w'); self.status.pack(side='left', fill='x', expand=True)
        self.cancel = Link(under, 'Cancel', self._cancel, bg=BG, color=BAD)
        self.det_link = Link(under, 'Show details', self._toggle_details, bg=BG, color=MUTED); self.det_link.pack(side='right')

        # result
        self.result = Surface(wrap, fill='#0f1a15', outline='#1f5a40')
        rb = self.result.body; rb.configure(bg='#0f1a15')
        tk.Label(rb, text='✓', bg='#0f1a15', fg=OK, font=(FONT_D, 18, 'bold')).pack(side='left', padx=(0, 12))
        rt = tk.Frame(rb, bg='#0f1a15'); rt.pack(side='left', fill='x', expand=True)
        tk.Label(rt, text='Your IPA is ready', bg='#0f1a15', fg=TEXT, font=(FONT, 11, 'bold'), anchor='w').pack(fill='x')
        self.res_path = tk.Label(rt, text='', bg='#0f1a15', fg=MUTED, font=(FONT, 9), anchor='w', justify='left'); self.res_path.pack(fill='x')
        self.res_hint = tk.Label(rt, text='', bg='#0f1a15', fg=FAINT, font=(FONT, 9), anchor='w', justify='left'); self.res_hint.pack(fill='x')
        Ghost(rb, 'Show in folder', self._open_out, bg='#0f1a15').pack(side='right')

        # capture IPA result (runtime-compiled shaders)
        self.cap_card = Surface(wrap, fill='#1b111c', outline=PINK)
        cb = self.cap_card.body; cb.configure(bg='#1b111c')
        tk.Label(cb, text='◈', bg='#1b111c', fg=PINK, font=(FONT_D, 18, 'bold')).pack(side='left', padx=(0, 12))
        ct = tk.Frame(cb, bg='#1b111c'); ct.pack(side='left', fill='x', expand=True)
        tk.Label(ct, text='Capture IPA ready — shader capture needed', bg='#1b111c', fg=TEXT, font=(FONT, 11, 'bold'), anchor='w').pack(fill='x')
        self.cap_path = tk.Label(ct, text='', bg='#1b111c', fg=MUTED, font=(FONT, 9), anchor='w', justify='left'); self.cap_path.pack(fill='x')
        self.cap_hint = tk.Label(ct, text='', bg='#1b111c', fg=FAINT, font=(FONT, 9), anchor='w', justify='left', wraplength=480); self.cap_hint.pack(fill='x')
        Ghost(cb, 'Show capture IPA in folder', self._open_capture, bg='#1b111c').pack(side='right', padx=(10, 0))

        # details (the log)
        self.det = tk.Frame(wrap, bg=BG)
        self.log = tk.Text(self.det, height=12, wrap='word', font=(MONO, 9), state='disabled', relief='flat', bg='#0d0d11', fg='#cfccd8',
                           insertbackground=PINK, selectbackground=PINK_LO, padx=12, pady=10, bd=0, **focus_style(BORDER))
        sb = ttk.Scrollbar(self.det, command=self.log.yview, style='Dark.Vertical.TScrollbar'); self.log.configure(yscrollcommand=sb.set)
        sb.pack(side='right', fill='y'); self.log.pack(fill='both', expand=True)
        for tag, col in (('red', BAD), ('ok', OK), ('dim', FAINT), ('pink', PINK_HI)): self.log.tag_configure(tag, foreground=col)

    def _intro(self):   # what a build uses when nothing is changed: the pipeline's own defaults
        self._write('NXNative for Windows\n', 'pink')
        for k, v in (('App name', "the game's own name"), ('Bundle ID', 'org.nxnativewindows.<title ID>'), ('Language', "the game's default (en-US when it has it)"),
                     ('IPA', 'saved next to your game files'), ('Package', 'one IPA, or app + data folder (step 03)'), ('Memory', 'Increased Memory Limit asked for (step 03)'), ('Signing', 'ad-hoc; SideStore re-signs it when you install')):
            self._write(f'  {k:<10}', 'dim'); self._write(f'{v}\n')
        self._write('\nPick the game files and prod.keys above, then press Build IPA.\n', 'dim')

    def _step(self, parent, n, title, sub):
        tk.Label(parent, text=f'{int(n):02d}', bg=CARD, fg=PINK, font=(MONO, 10, 'bold')).pack(side='left', anchor='n', pady=(2, 0))
        t = tk.Frame(parent, bg=CARD); t.pack(side='left', padx=(10, 12), fill='x', expand=True)
        tk.Label(t, text=title, bg=CARD, fg=TEXT, font=(FONT, 11, 'bold'), anchor='w').pack(fill='x')
        sub_lbl = tk.Label(t, text=sub, bg=CARD, fg=MUTED, font=(FONT, 9), anchor='w', justify='left'); sub_lbl.pack(fill='x')
        t.bind('<Configure>', lambda e, s=sub_lbl: s.configure(wraplength=max(160, e.width)))

    def _pill(self, text, color):
        style = 'Ok.Pill.TButton' if color == OK else 'Bad.Pill.TButton' if color == BAD else 'Pill.TButton'
        self.pill.configure(text=f'● {text}', style=style)

    def _entry(self, parent, var, placeholder=''):
        e = tk.Entry(parent, textvariable=var, bg=FIELD, fg=TEXT, insertbackground=PINK, relief='flat',
                     font=(FONT, 9), **focus_style(BORDER))
        return e

    def _build_advanced(self, parent):
        tk.Frame(parent, bg=BORDER, height=1).pack(fill='x', pady=(12, 12))
        grid = tk.Frame(parent, bg=CARD); grid.pack(fill='x')
        grid.columnconfigure(1, weight=1); grid.columnconfigure(3, weight=1)

        def lbl(r, c, text):
            tk.Label(grid, text=text, bg=CARD, fg=MUTED, font=(FONT, 9), anchor='w').grid(row=r, column=c, sticky='w', padx=(0 if c == 0 else 14, 8), pady=5)

        lbl(0, 0, 'App name')
        self._entry(grid, self.app_name_var).grid(row=0, column=1, sticky='ew', pady=5, ipady=4)
        lbl(0, 2, 'Language')
        ttk.Combobox(grid, textvariable=self.lang_var, values=LANGUAGES, state='readonly', style='Dark.TCombobox', width=12).grid(row=0, column=3, sticky='ew', pady=5)

        lbl(1, 0, 'Bundle ID')
        self._entry(grid, self.bundle_id_var).grid(row=1, column=1, sticky='ew', pady=5, ipady=4)
        lbl(1, 2, 'PSO iOS min')
        ttk.Combobox(grid, textvariable=self.pso_min_var, values=PSO_TARGETS, state='readonly', style='Dark.TCombobox', width=12).grid(row=1, column=3, sticky='ew', pady=5)

        lbl(2, 0, 'Custom icon')
        icon_f = tk.Frame(grid, bg=CARD); icon_f.grid(row=2, column=1, columnspan=3, sticky='ew', pady=5)
        self._entry(icon_f, self.icon_var).pack(side='left', fill='x', expand=True, ipady=4)
        Link(icon_f, 'Browse', self._pick_icon).pack(side='left', padx=(8, 4))
        Link(icon_f, 'Clear', lambda: self.icon_var.set(''), color=MUTED).pack(side='left')

        lbl(3, 0, 'Mods folder')
        mods_f = tk.Frame(grid, bg=CARD); mods_f.grid(row=3, column=1, columnspan=3, sticky='ew', pady=5)
        self._entry(mods_f, self.mods_var).pack(side='left', fill='x', expand=True, ipady=4)
        Link(mods_f, 'Browse', self._pick_mods).pack(side='left', padx=(8, 4))
        Link(mods_f, 'Auto', lambda: (self.mods_var.set(''), self._update_mods_summary()), color=MUTED).pack(side='left')

        self.mods_lbl = tk.Label(parent, text='', bg=CARD, fg=FAINT, font=(FONT, 9), anchor='w')
        self.mods_lbl.pack(fill='x', pady=(2, 6))
        features = tk.Frame(parent, bg=CARD); features.pack(fill='x', pady=4)
        for label, var in (('Apply mods', self.mods_enabled_var), ('Enable achievements', self.achievements_var)):
            tk.Checkbutton(features, text=label, variable=var, bg=CARD, fg=TEXT, selectcolor=FIELD,
                           activebackground=CARD, activeforeground=TEXT, font=(FONT, 9), **focus_style(CARD),
                           command=self._update_mods_summary).pack(side='left', padx=(0, 18))
        Link(features, 'View catalog', self._catalog).pack(side='right')

        checks = tk.Frame(parent, bg=CARD); checks.pack(fill='x', pady=(2, 0))
        tk.Checkbutton(checks, text='Show FPS counter in game', variable=self.show_fps_var, bg=CARD, fg=TEXT,
                       selectcolor=FIELD, activebackground=CARD, activeforeground=TEXT, font=(FONT, 9), bd=0, **focus_style(CARD)).pack(side='left', padx=(0, 18))
        tk.Checkbutton(checks, text='Clear shared compile cache (--clean-obj)', variable=self.clean_obj_var, bg=CARD, fg=MUTED,
                       selectcolor=FIELD, activebackground=CARD, activeforeground=TEXT, font=(FONT, 9), bd=0, **focus_style(CARD)).pack(side='left')

    def _toggle_adv(self):
        self.adv_open = not self.adv_open
        if self.adv_open:
            self.adv.pack(fill='x')
            self.adv_link.configure(text='Advanced options ▾', fg=PINK)
            self._update_mods_summary()
        else:
            self.adv.pack_forget()
            self.adv_link.configure(text='Advanced options ▸', fg=MUTED)
        self.after_idle(self._fit_all)

    def _active_mods_dir(self):
        explicit = self.mods_var.get().strip()
        if explicit:
            p = Path(explicit)
            return p if p.is_dir() else None
        if not self.files: return None
        p = Path(self.files[0]).parent / 'mods'
        return p if p.is_dir() else None

    def _update_mods_summary(self):
        if not hasattr(self, 'mods_lbl'): return
        if not self.mods_enabled_var.get():
            self.mods_lbl.configure(text='Mods are disabled for this build.', fg=MUTED)
            return
        md = self._active_mods_dir()
        if not md:
            self.mods_lbl.configure(text='Mods: none detected (auto-detects a mods/ folder beside your game files)', fg=FAINT)
            return
        try:
            import mods as mods_mod
            pfs, rds, names = mods_mod.summarize(md)
            if pfs or rds:
                self.mods_lbl.configure(text=f'Mods detected in {md}: {", ".join(names)} ({len(pfs)} code patch(es), {len(rds)} RomFS folder(s))', fg=OK)
            else:
                self.mods_lbl.configure(text=f'Mods folder {md} contains no .ips / .pchtxt / romfs mods yet', fg=MUTED)
        except Exception:
            self.mods_lbl.configure(text=f'Mods folder: {md}', fg=MUTED)

    def _pick_icon(self):
        if self.proc or self.staging: return
        f = filedialog.askopenfilename(title='Choose app icon', initialdir=self._initial(), filetypes=[('Images', '*.png *.jpg *.jpeg'), ('All files', '*.*')])
        if f: self.icon_var.set(str(Path(f)))

    def _pick_mods(self):
        if self.proc or self.staging: return
        d = filedialog.askdirectory(title='Choose mods folder', initialdir=self._initial())
        if d: self.mods_var.set(str(Path(d))); self._update_mods_summary()

    def _on_drop(self, paths):
        if self.proc or self.staging: return
        added = False
        for raw in paths:
            p = Path(raw)
            if p.is_file():
                ext = p.suffix.lower()
                if ext in GAME_EXT:
                    sp = str(p)
                    if sp not in self.files: self.files.append(sp); added = True
                elif ext == '.keys' or p.name.lower() == 'prod.keys':
                    self.keys = str(p); added = True
                elif ext in ('.png', '.jpg', '.jpeg') and self.adv_open:
                    self.icon_var.set(str(p))
            elif p.is_dir():
                if p.name.lower() == 'mods' or (p / 'exefs').is_dir() or (p / 'romfs').is_dir():
                    self.mods_var.set(str(p)); self._update_mods_summary()
                else:
                    found = sorted(str(x) for x in p.iterdir() if x.is_file() and x.suffix.lower() in GAME_EXT)
                    for f in found:
                        if f not in self.files: self.files.append(f); added = True
                    if not self.keys and (p / 'prod.keys').is_file():
                        self.keys = str(p / 'prod.keys'); added = True
        if added:
            self._after_pick()

    def _refresh(self):
        self._queue_label()
        for wdg in self.rows.winfo_children(): wdg.destroy()
        if not self.files:
            self.rows.pack_forget(); self.drop.pack(fill='x'); self.more.pack_forget()
        else:
            self.drop.pack_forget(); self.rows.pack(fill='x'); self.more.pack(side='right')
            for i, f in enumerate(self.files):
                p = Path(f); r = Surface(self.rows, pad=10, radius=12, fill=FIELD, outline=BORDER, bg=CARD); r.pack(fill='x', pady=(0, 6))
                rb = r.body; rb.configure(bg=FIELD)
                tid = title_id([f])   # base titles end in 000, updates in 800, DLC in anything else
                kind = (p.suffix[1:].upper() if not tid else 'BASE' if tid.endswith('000') else 'UPD' if tid.endswith('800') else 'DLC')
                Badge(rb, kind, bg=FIELD, size=32).pack(side='left')
                name = p.name if len(p.name) < 62 else p.name[:58] + '…'
                tk.Label(rb, text=name, bg=FIELD, fg=TEXT, font=(FONT, 10), anchor='w').pack(side='left', padx=12, fill='x', expand=True)
                x = ttk.Button(rb, text='Remove', command=lambda i=i: self._remove(i), style='Remove.TButton', cursor='hand2', takefocus=True)
                _bind_activate(x)
                x.pack(side='right', padx=(10, 4))
                tk.Label(rb, text=human(p.stat().st_size) if p.exists() else 'missing', bg=FIELD, fg=MUTED, font=(FONT, 9)).pack(side='right')
        for wdg in self.key_row.winfo_children(): wdg.destroy()
        r = Surface(self.key_row, pad=10, radius=12, fill=FIELD, outline=BORDER, bg=CARD); r.pack(fill='x')
        rb = r.body; rb.configure(bg=FIELD)
        if self.keys:
            Badge(rb, 'KEY', bg=FIELD, size=32).pack(side='left')
            tk.Label(rb, text=self.keys, bg=FIELD, fg=TEXT, font=(FONT, 10), anchor='w').pack(side='left', padx=12, fill='x', expand=True)
            tk.Label(rb, text='✓', bg=FIELD, fg=OK, font=(FONT, 11, 'bold')).pack(side='right', padx=4)
        else:
            Badge(rb, 'KEY', bg=FIELD, size=32, fill=FIELD_HI, fg=FAINT).pack(side='left')
            tk.Label(rb, text='No prod.keys selected yet', bg=FIELD, fg=FAINT, font=(FONT, 10), anchor='w').pack(side='left', padx=12)
        for i, tl in enumerate(self.tiles): tl.select(i == int(self.split))
        for i, tl in enumerate(self.iml_tiles): tl.select(i == int(not self.iml))
        what = 'The IPA and its data folder are' if self.split else 'The IPA is'
        if self.out: self.out_lbl.configure(text=f'Saves to  {self.out}'); self.out_reset.pack(side='left')
        else: self.out_lbl.configure(text=f'{what} saved next to your game files'); self.out_reset.pack_forget()
        if not self.proc and not self.staging:
            is_nup = bool(self.files) and all(Path(f).suffix.lower() == '.nup' for f in self.files)
            if self.files and (self.keys or is_nup): self.btn.set('ready', 'Build IPA')
            else: self.btn.set('disabled', 'Add game files and prod.keys to start')
        self._update_mods_summary()
        self.after_idle(self._fit_all)

    # ---- pickers ----
    def _initial(self): return self.s.get('dir') or str(Path.home())

    def _add_files(self):
        if self.proc or self.staging: return
        fs = filedialog.askopenfilenames(title='Choose game files', initialdir=self._initial(), filetypes=[('Switch / Switch 2 games', '*.nsp *.xci *.nsz *.xcz *.nup'), ('All files', '*.*')])
        if fs:
            self.s['dir'] = str(Path(fs[0]).parent)
            for f in fs:
                if str(Path(f)) not in self.files: self.files.append(str(Path(f)))
            self._after_pick()

    def _add_folder(self):
        if self.proc or self.staging: return
        d = filedialog.askdirectory(title='Choose the game folder', initialdir=self._initial())
        if not d: return
        self.s['dir'] = d
        found = sorted(str(p) for p in Path(d).iterdir() if p.suffix.lower() in GAME_EXT)
        if not found: messagebox.showwarning('No game files', f'No NSP / XCI / NSZ / XCZ files in\n{d}'); return
        if len({title_id([f])[:12] for f in found if title_id([f])}) > 1:
            messagebox.showinfo('More than one game', 'This folder holds several games. Remove the other games\' files from the list (Remove).')
        if not set(found).intersection(self.files): self._apply_options({})
        self.files = found
        if not self.keys and (Path(d) / 'prod.keys').is_file(): self.keys = str(Path(d) / 'prod.keys')
        self._after_pick()

    def _after_pick(self):
        if self.files and (game := self.library.games.get(library.key(self.files))):
            self._apply_options(game['options'])
        if not self.keys:
            for f in self.files:
                k = Path(f).parent / 'prod.keys'
                if k.is_file(): self.keys = str(k); break
        self.result.pack_forget(); self.cap_card.pack_forget(); self._refresh()

    def _remove(self, i):
        if self.proc or self.staging: return
        del self.files[i]
        if not self.files: self._apply_options({})
        self._after_pick()

    def _pick_keys(self):
        if self.proc or self.staging: return
        f = filedialog.askopenfilename(title='Choose prod.keys', initialdir=str(Path(self.keys).parent) if self.keys else self._initial(), filetypes=[('Keys', '*.keys'), ('All files', '*.*')])
        if f: self.keys = str(Path(f)); self._refresh()

    def _pick_out(self):
        f = filedialog.asksaveasfilename(title='Save the IPA as', defaultextension='.ipa', filetypes=[('IPA', '*.ipa')], initialdir=self._initial())
        if f: self.out = str(Path(f)); self._refresh()

    def _reset_out(self): self.out = ''; self._refresh()

    def _set_split(self, v):
        if self.proc or self.staging: return
        self.split = v; self.s['split'] = v; save_settings(self.s); self._refresh()

    def _set_iml(self, v):
        if self.proc or self.staging: return
        self.iml = v; self.s['iml'] = v; save_settings(self.s); self._refresh()

    def _sync_scroll(self):
        self._canvas.update_idletasks()
        bbox = self._canvas.bbox('all')
        if bbox:
            self._canvas.configure(scrollregion=bbox)

    def _scroll_into_view(self, widget):
        if not widget or not widget.winfo_exists() or widget.winfo_toplevel() != self:
            return
        p = widget
        while p is not None and p is not self._inner:
            p = p.master
        if p is None:
            return
        self._canvas.update_idletasks()
        bbox = self._canvas.bbox('all')
        if not bbox:
            return
        total_h = bbox[3] - bbox[1]
        view_h = self._canvas.winfo_height()
        if total_h <= view_h or view_h <= 1:
            return
        wy = widget.winfo_rooty() - self._inner.winfo_rooty()
        wh = widget.winfo_height()
        top_frac, bot_frac = self._canvas.yview()
        view_top, view_bot = top_frac * total_h, bot_frac * total_h
        margin = 24
        if wy < view_top + margin:
            self._canvas.yview_moveto(max(0.0, (wy - margin) / total_h))
        elif wy + wh > view_bot - margin:
            self._canvas.yview_moveto(min(1.0, (wy + wh + margin - view_h) / total_h))

    def _bind_dialog_close(self, win, trigger=None):
        def _close(*_):
            if win.winfo_exists():
                win.destroy()
            if trigger and trigger.winfo_exists():
                trigger.focus_set()
        win.bind('<Escape>', _close)
        win.protocol('WM_DELETE_WINDOW', _close)
        return _close

    def _fit_all(self):
        Surface.fit_all(self)
        self._sync_scroll()

    def _toggle_details(self):
        self.details = not self.details
        if self.details: self.det.pack(fill='both', expand=True, pady=(12, 0)); self.det_link.configure(text='Hide details')
        else: self.det.pack_forget(); self.det_link.configure(text='Show details')
        self.after_idle(self._fit_all)

    # ---- local library and sequential builds ----
    def _apply_options(self, options):
        for k, default in library.DEFAULTS.items():
            value = options.get(k, default)
            if k in ('out', 'iml', 'split'): setattr(self, k, value)
            else: getattr(self, {'mods_dir': 'mods', 'pso_ios_min': 'pso_min'}.get(k, k) + '_var').set(value)
        self.clean_obj_var.set(False)

    def _load_game(self, game):
        if self.proc or self.staging: return
        self.files = game['files'].copy()
        self._apply_options(game['options'])
        if self.files and not self.keys:
            candidate = Path(self.files[0]).parent / 'prod.keys'
            if candidate.is_file(): self.keys = str(candidate)
        self.result.pack_forget(); self.cap_card.pack_forget()
        self.live.configure(text=game.get('name', ''))
        self._refresh()

    def _new_game(self):
        if not self.proc and not self.staging and not self.running_queue:
            self._load_game(dict(files=[], options={}))

    def _remember(self, enqueue=False):
        if self.proc or self.staging: return
        self._save_prefs()
        try:
            game = self.library.remember(library.selection(self.files, self.s))
            if enqueue: self.library.enqueue(game)
        except (ValueError, OSError) as exc:
            messagebox.showwarning('Game library', str(exc)); return
        self.live.configure(text=('Queued  ·  ' if enqueue else 'Saved  ·  ') + game['name'])
        self._queue_label()

    def _queue_label(self):
        self.queue_link.configure(text=f'Queue  {len(self.library.queue)}')
        if self.browser and self.browser.winfo_exists(): self.browser.redraw()

    def _next(self):
        if self.proc or self.staging or not self.running_queue: return
        if not self.library.queue:
            self.running_queue = False
            self.live.configure(text='Queue finished. Open History for results.')
            self._queue_label()
            return
        job = self.library.queue[0]
        self._load_game(job)
        if not self._start(queued=True):
            self.running_queue = False
            self.live.configure(text='Queue paused. Check the first game and resume.')
            self._queue_label()

    def _tick(self):
        if self.proc and self.current:
            elapsed = time.time() - self.started
            eta = self.library.estimate(self.current['id'], elapsed)
            left = f'    About {duration(eta)} left based on history' if eta else ''
            count = f'    {len(self.library.queue)-1} waiting' if self.queued_job else ''
            self.live.configure(text=f'{self.current["name"]}    {duration(elapsed)} elapsed{left}{count}')
        self.after(1000, self._tick)

    def _browse(self, tab):
        if not (self.browser and self.browser.winfo_exists()):
            cur = self.focus_get()
            self._browser_trigger = cur if (cur and cur.winfo_toplevel() == self) else None
        if self.browser and self.browser.winfo_exists(): self.browser.destroy()
        win = self.browser = tk.Toplevel(self)
        win.title('NXNative  ·  ' + tab); win.configure(bg=BG); win.geometry('930x555'); win.minsize(750, 440)
        dark_title_bar(win)
        head = tk.Frame(win, bg=BG); head.pack(fill='x', padx=20, pady=18)
        for label in ('Library', 'Queue', 'History'):
            active = label == tab
            tf = tk.Frame(head, bg=BG); tf.pack(side='left', padx=(0, 20))
            Link(tf, label, lambda page=label: self._browse(page), bg=BG, size=12,
                 color=PINK_HI if active else MUTED, weight='bold' if active else 'normal').pack(side='top')
            tk.Frame(tf, height=2, bg=PINK_HI if active else BG).pack(side='top', fill='x', pady=(2, 0))
        query = tk.StringVar(win)
        if tab != 'Queue':
            self._entry(head, query).pack(side='right', ipady=5)
            tk.Label(head, text='Search', bg=BG, fg=MUTED, font=(FONT, 9)).pack(side='right', padx=10)
        footer = tk.Frame(win, bg=BG); footer.pack(side='bottom', fill='x', padx=20, pady=16)
        body = tk.Frame(win, bg=BG); body.pack(fill='both', expand=True, padx=20)
        right = tk.Frame(body, bg=CARD, width=252)
        right.pack(side='right', fill='y', padx=(14, 0)); right.pack_propagate(False)
        sty = ttk.Style(self)
        sty.configure('Games.Treeview', background=CARD, fieldbackground=CARD, foreground=TEXT, rowheight=39,
                      font=(FONT, 10), borderwidth=FOCUS_THICKNESS, bordercolor=BG, lightcolor=BG, darkcolor=BG, relief='flat')
        sty.map('Games.Treeview', background=[('selected', PINK_DEEP)], foreground=[('selected', PINK_HI)],
                bordercolor=[('focus', FOCUS_COLOR)], lightcolor=[('focus', FOCUS_COLOR)], darkcolor=[('focus', FOCUS_COLOR)])
        sty.configure('Games.Treeview.Heading', background=FIELD, foreground=MUTED, relief='flat', font=(FONT, 9))
        columns = ('Game', 'Version', 'Status', 'Duration' if tab != 'History' else 'Built')
        table = ttk.Treeview(body, columns=columns, show='headings', style='Games.Treeview',
                             selectmode='extended' if tab == 'Library' else 'browse')
        for col, width in zip(columns, (220, 84, 98, 116 if tab == 'History' else 80)):
            table.heading(col, text=col, anchor='w')
            table.column(col, width=width, minwidth=56, stretch=col == 'Game', anchor='w')
        bar = ttk.Scrollbar(body, command=table.yview, style='Dark.Vertical.TScrollbar')
        table.configure(yscrollcommand=bar.set)
        bar.pack(side='right', fill='y'); table.pack(fill='both', expand=True)
        rows = {}
        lib = self.library

        def selected():
            return [rows[k] for k in table.selection() if k in rows]

        def details(event=None):
            for widget in right.winfo_children(): widget.destroy()
            games = selected()
            def line(text, color=TEXT, size=10):
                tk.Label(right, text=text, wraplength=220, justify='left', anchor='w', bg=CARD, fg=color,
                         font=(FONT, size)).pack(fill='x', padx=15, pady=3)
            if not games:
                line({'Library': 'Choose game files in the builder, then save them to your library.',
                      'Queue': 'Add a game from the builder or library to begin.',
                      'History': 'Finished builds will appear here.'}[tab] if not rows else 'Select a game.', MUTED)
                return
            if len(games) > 1:
                line(f'{len(games)} games selected', PINK_HI, 13)
                line('Add them to the queue to build in order.', MUTED)
                return
            g = games[0]
            thumb = tk.Label(right, bg=PINK_DEEP, fg=PINK_HI, font=(FONT_D, 24, 'bold'),
                             text=g['name'][:2].upper(), width=5, height=2)
            thumb.pack(anchor='w', padx=15, pady=(14, 8))
            try:
                if cover := library.cover_path(g):
                    from PIL import Image, ImageTk
                    with Image.open(cover) as image:
                        image.thumbnail((104, 104))
                        thumb.photo = ImageTk.PhotoImage(image, master=win)
                        thumb.configure(image=thumb.photo, width=image.width, height=image.height)
            except (ImportError, OSError, ValueError, tk.TclError): pass
            line(g['name'], TEXT, 12)
            line(g['title_id'] or 'Title ID available after build', MUTED, 9)
            opt = g['options']
            line(('App + data' if opt['split'] else 'Single IPA') + '  ·  ' + opt['lang'], PINK_HI)
            count = len(g['files'])
            line(f'{count} {"file" if count == 1 else "files"} in {Path(g["files"][0]).parent}', MUTED, 9)
            if tab == 'History':
                stages = g.get('stages', [])
                reused = sum(s['reused'] for s in stages)
                line(f'{duration(g["elapsed"])} elapsed  ·  {reused} stages reused', MUTED, 9)
                if g.get('error'): line(g['error'][:140], BAD, 9)
                for stage in sorted(stages, key=lambda s: -s['seconds'])[:3]:
                    line(f'{stage["name"]}   {stage["seconds"]:.1f} s', TEXT, 9)
            elif tab == 'Library':
                line('Ctrl-click to select multiple games.', MUTED, 9)

        def redraw(*_):
            old = table.selection()
            table.delete(*table.get_children()); rows.clear()
            items = (list(lib.games.values()) if tab == 'Library' else lib.queue if tab == 'Queue' else lib.history)
            for i, g in enumerate(items):
                if query.get().casefold() not in (g['name'] + ' ' + g['title_id']).casefold(): continue
                status = g.get('status', 'Saved')
                if tab == 'Queue': status = 'Running' if i == 0 and self.queued_job else 'Waiting'
                elif tab == 'Library' and not all(Path(f).is_file() for f in g['files']): status = 'Missing files'
                when = time.strftime('%d %b %H:%M', time.localtime(g['when'])) if tab == 'History' else duration(g.get('elapsed'))
                rows[str(i)] = g
                table.insert('', 'end', iid=str(i), values=(g['name'], g['version'] or '—', status, when))
            if rows: table.selection_set([k for k in old if k in rows] or [next(iter(rows))])
            details()

        def open_game(*_):
            if self.proc or self.staging or self.running_queue or len(selected()) != 1: return
            self._load_game(selected()[0]); win.destroy()
            self._canvas.yview_moveto(0)

        def add():
            try:
                for game in selected():
                    if game['id'] not in lib.games: lib.remember(dict(game))
                    lib.enqueue(game)
            except (ValueError, OSError) as e: messagebox.showwarning('Queue', str(e), parent=win)
            self._queue_label()
            if lib.queue: self._browse('Queue')

        def remove():
            if not selected(): return
            if tab == 'Queue':
                if self.running_queue or self.queued_job: return
                lib.queue.remove(selected()[0])
            else:
                if not messagebox.askyesno('Forget selection', 'Remove from the library? Files, history and queued builds stay on disk.', parent=win): return
                for game in selected(): lib.games.pop(game['id'], None)
            lib.save(); self._queue_label()

        def run():
            if self.running_queue:
                self.running_queue = False
                self._browse('Queue')
            elif lib.queue and not self.proc and not self.staging and not self.maintenance:
                win.destroy(); self.running_queue = True; self._next()

        def reveal():
            if not selected(): return
            path = selected()[0].get('ipa')
            if path and Path(path).exists(): self._reveal_in_folder(path)
            else: messagebox.showinfo('Output', 'No IPA is available at the saved location.', parent=win)

        def logs():
            if not selected(): return
            folder = selected()[0].get('build')
            if folder and (Path(folder) / 'logs').is_dir(): self._reveal_in_folder(Path(folder) / 'logs')
            else: messagebox.showinfo('Logs', 'No stage logs are available for this build.', parent=win)

        def action(label, command, primary=False):
            btn = ttk.Button(footer, text=label, command=command,
                             style='DialogPrimary.TButton' if primary else 'Ghost.TButton', cursor='hand2', takefocus=True)
            _bind_activate(btn)
            btn.pack(side='left', padx=(0, 10))
        if tab == 'Queue':
            action('Pause after current' if self.running_queue else 'Run queue', run, True)
            action('Remove from queue', remove)
        else:
            action('Load in builder', open_game, True)
            action('Add to queue', add)
            action('Show IPA', reveal)
            if tab == 'History': action('Show logs', logs)
            if tab == 'Library': action('Forget', remove)
        table.bind('<<TreeviewSelect>>', details)
        if tab != 'Queue':
            table.bind('<Double-1>', open_game); table.bind('<Return>', open_game)
        self._bind_dialog_close(win, getattr(self, '_browser_trigger', None))
        query.trace_add('write', redraw)
        win.redraw = redraw
        redraw()
        table.focus_set()

    def _cache(self):
        trigger = self.focus_get()
        if trigger and trigger.winfo_toplevel() != self: trigger = None
        win = tk.Toplevel(self); win.configure(bg=BG); win.title('Build cache'); dark_title_bar(win)
        win.geometry('660x440')
        tk.Label(win, text='Build cache', bg=BG, fg=TEXT, font=(FONT_D, 17, 'bold')).pack(anchor='w', padx=18, pady=(18, 4))
        tk.Label(win, text='Only regenerated compiler files are listed. Games, saves, tools and IPAs stay in place.',
                 bg=BG, fg=MUTED, font=(FONT, 10)).pack(anchor='w', padx=18, pady=6)
        choices = tk.Listbox(win, selectmode='extended', exportselection=False, bg=CARD, fg=TEXT,
                             selectbackground=PINK_DEEP, selectforeground=PINK_HI, font=(FONT, 11),
                             relief='flat', **focus_style(BORDER))
        choices.pack(fill='both', expand=True, padx=18, pady=10)
        info = tk.Label(win, bg=BG, fg=MUTED, font=(FONT, 10)); info.pack(anchor='w', padx=18)
        groups = []
        busy = False
        def selected_indices(): return [i for i in choices.curselection() if i < len(groups)]
        def selected(): return [p for i in selected_indices() for p in groups[i][0]]
        def selected_mb(): return sum(groups[i][1] for i in selected_indices())
        def group_size_mb(paths):
            total = 0
            for p in paths:
                try: total += p.stat().st_size
                except OSError: pass
            return total / 2**20
        def display(*_):
            if busy: return
            total_mb = sum(size_mb for _, size_mb in groups)
            info.configure(text=f'{total_mb:,.1f} MB total    ·    {selected_mb():,.1f} MB selected')
        def populate():
            nonlocal busy
            if busy: return
            busy = True
            choices.delete(0, 'end'); groups.clear()
            info.configure(text='Scanning build cache…')
            games = list(self.library.games.values())
            def scan():
                found, err = [], None
                try:
                    for title, files in library.cache_groups(games):
                        if files:
                            found.append((title, files, group_size_mb(files)))
                except OSError as exc:
                    err = exc
                def apply():
                    nonlocal busy
                    if not win.winfo_exists(): return
                    busy = False
                    choices.delete(0, 'end'); groups.clear()
                    for title, files, size_mb in found:
                        groups.append((files, size_mb))
                        choices.insert('end', f'  {title}    ·    {size_mb:,.1f} MB')
                    display()
                    if err is not None:
                        messagebox.showerror('Cache', str(err), parent=win)
                self.q.put(('cache', (win, apply)))
            threading.Thread(target=scan, daemon=True).start()
        def clear():
            nonlocal busy
            if busy: return
            files = selected()
            if self.proc or self.staging or self.maintenance or self.running_queue:
                messagebox.showinfo('Busy', 'Wait until the current task finishes.', parent=win); return
            if files and messagebox.askyesno('Clear cache', f'Remove {selected_mb():,.1f} MB of compiler files? Future builds may take longer.', parent=win):
                busy = True
                info.configure(text='Clearing selected cache files…')
                games = list(self.library.games.values())
                def remove():
                    err = None
                    try: library.clear_cache(games, files)
                    except OSError as exc: err = exc
                    def done():
                        nonlocal busy
                        if not win.winfo_exists(): return
                        busy = False
                        if err is not None: messagebox.showerror('Cache', str(err), parent=win)
                        populate()
                    self.q.put(('cache', (win, done)))
                threading.Thread(target=remove, daemon=True).start()
        choices.bind('<<ListboxSelect>>', display)
        Ghost(win, 'Clear selected', clear, bg=BG).pack(anchor='e', padx=18, pady=12)
        self._bind_dialog_close(win, trigger)
        populate()
        choices.focus_set()
        return win

    def _catalog(self):
        if not self.files: return
        trigger = self.focus_get()
        if trigger and trigger.winfo_toplevel() != self: trigger = None
        game = self.library.games.get(library.key(self.files)) or library.identify(self.files)
        tid = game.get('title_id', '')
        path = REPO / 'dm/games' / tid / 'achievements.tsv'
        if not re.fullmatch('[0-9A-Fa-f]{16}', tid) or not path.is_file():
            messagebox.showinfo('Achievements', 'No bundled catalog for this selection. Automatic achievement hooks can still run.'); return
        win = tk.Toplevel(self); win.title(game['name'] + ' · Achievements'); dark_title_bar(win)
        box = tk.Text(win, bg=CARD, fg=TEXT, font=(FONT, 11), wrap='word', padx=18, pady=16,
                      **focus_style(BORDER))
        box.pack(fill='both', expand=True)
        box.tag_configure('title', foreground=PINK_HI, font=(FONT, 12, 'bold'))
        for row in path.read_text(encoding='utf-8').splitlines():
            if row.startswith(('#', 'id\t')): continue
            fields = row.split('\t')
            if len(fields) >= 3:
                box.insert('end', fields[1] + '\n', 'title')
                box.insert('end', fields[2] + '\n\n')
        box.configure(state='disabled')
        self._bind_dialog_close(win, trigger)
        box.focus_set()

    def _updates(self, automatic=False):
        if getattr(self, 'checking', False): return
        self.checking = True
        def check():
            import updates
            try: msg, url = updates.check()
            except Exception as exc:
                msg, url = f'Could not check the fork for updates. {exc}', ''
            self.q.put(('updates', (automatic, msg, url)))
        threading.Thread(target=check, daemon=True).start()

    def _update_result(self, automatic, msg, url):
        self.checking = False
        self.update_link.configure(text='Update available' if url else 'Updates')
        if automatic: return
        if url and messagebox.askyesno('Windows updates', msg + '\n\nOpen the fork in your browser?'):
            import webbrowser
            webbrowser.open(url)
        elif not url: messagebox.showinfo('Windows updates', msg)

    def _setup(self):
        if self.proc or self.staging or self.maintenance or self.running_queue: return
        if not messagebox.askyesno('Set up Windows tools',
                'Install missing Python packages, .NET 10, LLVM, Vulkan SDK, Zstandard and the local ARM32 compiler?\n\n'
                'WinGet package and source agreements will be accepted. Apple downloads are separate.',
                parent=self._doctor_win): return
        self._maintenance([console_python(), '-u', str(REPO / 'scripts/setup_windows.py'), '--apply', '--arm32'])

    def _maintenance(self, cmd):
        if self.proc or self.staging or self.maintenance or self.running_queue: return
        self.maintenance = True
        self._pill('Setting up tools…', MUTED)
        if self._doctor_win and self._doctor_win.winfo_exists(): self._doctor_win.destroy()
        if not self.details: self._toggle_details()
        self.after_idle(lambda: self._canvas.yview_moveto(1))
        def task():
            try:
                env = dict(os.environ, PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
                with subprocess.Popen(cmd, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      text=True, encoding='utf-8', errors='replace', env=env,
                                      creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as p:
                    for line in p.stdout: self.q.put(('line', line.rstrip()))
                    rc = p.wait()
            except OSError as exc:
                self.q.put(('line', str(exc))); rc = 1
            self.q.put(('maintenance', rc))
        threading.Thread(target=task, daemon=True).start()

    # ---- toolchain ----
    def _doctor(self):
        try:
            import doctor
            self.q.put(('doctor', doctor.checks()))
        except Exception as e:
            self.q.put(('doctor', [{'name': f'doctor.py: {e}', 'ok': False, 'detail': '', 'how': '', 'required': True}]))

    def _recheck_doctor(self):
        self._pill('Checking tools…', FAINT)
        threading.Thread(target=self._doctor, daemon=True).start()

    def _open_doctor(self):
        if self._doctor_win and self._doctor_win.winfo_exists():
            self._doctor_win.lift(); self._render_doctor_dialog(); return
        trigger = self.focus_get()
        if trigger and trigger.winfo_toplevel() != self: trigger = None
        win = tk.Toplevel(self)
        win.title('NXNative Toolchain Check'); win.configure(bg=BG); win.geometry('820x540'); win.minsize(700, 380)
        self._doctor_win = win
        dark_title_bar(win)
        top = tk.Frame(win, bg=BG); top.pack(fill='x', padx=18, pady=(16, 10))
        tk.Label(top, text='Toolchain & Dependencies', bg=BG, fg=TEXT, font=(FONT_D, 14, 'bold')).pack(side='left')
        btns = tk.Frame(top, bg=BG); btns.pack(side='right')
        if os.name == 'nt':
            Ghost(btns, 'Install missing', self._setup, bg=BG, height=30).pack(side='left', padx=(0, 8))
        automatic = tk.BooleanVar(win, self.s.get('check_updates', True))
        def toggle():
            self.s['check_updates'] = automatic.get()
            save_settings(self.s)
        tk.Checkbutton(win, text='Check the Windows fork for updates at startup', variable=automatic, command=toggle,
                       bg=BG, fg=TEXT, activebackground=BG, activeforeground=TEXT, selectcolor=FIELD,
                       font=(FONT, 10), **focus_style(BG)).pack(side='bottom', anchor='w', padx=18, pady=(0, 12))
        Ghost(btns, 'Extract Xcode.xip…', self._extract_xip, bg=BG, height=30).pack(side='left', padx=(0, 8))
        Ghost(btns, 'Re-check', self._recheck_doctor, bg=BG, height=30).pack(side='left')

        box_f = tk.Frame(win, bg=BG); box_f.pack(fill='both', expand=True, padx=18, pady=(0, 16))
        txt = tk.Text(box_f, wrap='word', font=(MONO, 9), state='disabled', relief='flat', bg='#0d0d11', fg='#cfccd8',
                      padx=12, pady=10, bd=0, **focus_style(BORDER))
        sb = ttk.Scrollbar(box_f, command=txt.yview, style='Dark.Vertical.TScrollbar'); txt.configure(yscrollcommand=sb.set)
        sb.pack(side='right', fill='y'); txt.pack(fill='both', expand=True)
        for tag, col in (('ok', OK), ('bad', BAD), ('opt', MUTED), ('dim', FAINT), ('head', TEXT)):
            txt.tag_configure(tag, foreground=col)
        self._doctor_box = txt
        self._bind_dialog_close(win, trigger)
        self._render_doctor_dialog()
        txt.focus_set()

    def _render_doctor_dialog(self):
        if not self._doctor_box or not self._doctor_box.winfo_exists(): return
        t = self._doctor_box
        t.configure(state='normal'); t.delete('1.0', 'end')
        if not self.doctor_results:
            t.insert('end', 'Checking toolchain…\n', 'dim')
        else:
            for r in self.doctor_results:
                ok = r.get('ok')
                req = r.get('required', True)
                mark, tag = ('[ok ]', 'ok') if ok else (('[MISS]', 'bad') if req else ('[opt ]', 'opt'))
                t.insert('end', f'{mark} ', tag)
                t.insert('end', r.get('name', ''), 'head')
                if r.get('detail'): t.insert('end', f': {r["detail"]}', 'dim')
                t.insert('end', '\n')
                if not ok and r.get('how'):
                    t.insert('end', f'       → {r["how"]}\n', 'dim')
        t.configure(state='disabled')

    def _extract_xip(self):
        if self.proc or self.staging:
            messagebox.showinfo('Busy', 'Wait for the current task to finish before extracting Xcode.xip.')
            return
        xip = filedialog.askopenfilename(title='Choose Xcode_*.xip', initialdir=self._initial(), filetypes=[('Xcode XIP archive', '*.xip'), ('All files', '*.*')])
        if not xip: return
        if not self.details: self._toggle_details()
        self._write(f'\nExtracting iPhoneOS.sdk from {xip}…\n', 'pink')
        cmd = [console_python(), '-u', str(WIN / 'sdk/extract_xip.py'), xip]
        self._maintenance(cmd)

    # ---- build ----
    def _save_prefs(self):
        self.s.update(
            files=self.files, keys=self.keys,
            split=self.split, iml=self.iml, out=self.out,
            achievements=self.achievements_var.get(), mods_enabled=self.mods_enabled_var.get(),
            app_name=self.app_name_var.get().strip(),
            lang=self.lang_var.get(),
            bundle_id=self.bundle_id_var.get().strip(),
            show_fps=bool(self.show_fps_var.get()),
            icon=self.icon_var.get().strip(),
            mods_dir=self.mods_var.get().strip(),
            pso_ios_min=self.pso_min_var.get(),
        )
        save_settings(self.s)

    def _start(self, queued=False):
        if self.maintenance or self.proc or self.staging or (self.running_queue and not queued): return
        if not self.files or any(not Path(f).is_file() for f in self.files):
            messagebox.showwarning('Game files', 'A game file is missing. Check the selection.'); return
        is_nup = bool(self.files) and all(Path(f).suffix.lower() == '.nup' for f in self.files)
        if not is_nup and not Path(self.keys).is_file():
            messagebox.showwarning('prod.keys', 'Choose your prod.keys file before starting.'); return
        self._save_prefs()
        try:
            game = library.selection(self.files, self.s)
            if not queued: self.library.remember(game)
            elif game['id'] in self.library.games:
                # Preserve the resolved title and work folder when resuming an existing build.
                prior = self.library.games[game['id']]
                for field in ('name', 'title_id', 'build', 'cover', 'version'):
                    if prior.get(field): game[field] = prior[field]
        except (ValueError, OSError) as exc:
            messagebox.showerror('Game files', str(exc)); return
        if self.icon_var.get().strip() and not Path(self.icon_var.get().strip()).is_file():
            messagebox.showwarning('Custom icon', 'The selected icon file does not exist.'); return
        if self.mods_enabled_var.get() and self.mods_var.get().strip() and not Path(self.mods_var.get().strip()).is_dir():
            messagebox.showwarning('Mods', 'Choose an existing mods folder or disable mods.'); return
        snap = dict(
            game=game,
            queued=queued,
            files=list(self.files),
            keys=self.keys,
            is_nup=is_nup,
            out=self.out,
            split=self.split,
            iml=self.iml,
            app_name=self.app_name_var.get(),
            lang=self.lang_var.get(),
            bundle_id=self.bundle_id_var.get(),
            show_fps=bool(self.show_fps_var.get()),
            icon=self.icon_var.get(),
            mods_enabled=bool(self.mods_enabled_var.get()),
            mods_active=self._active_mods_dir(),
            pso_ios_min=self.pso_min_var.get(),
            clean_obj=bool(self.clean_obj_var.get()),
            achievements=bool(self.achievements_var.get()),
        )
        if is_nup and len(self.files) == 1:
            return self._launch_build(snap, Path(snap['files'][0]), None)
        self.staging, self.cancelled = True, False
        self.current, self.stages, self.queued_job = game, [], queued
        self.result.pack_forget(); self.cap_card.pack_forget()
        self._clear_log()
        self._queue_label()
        self.btn.set('running', 'Staging game files…', 0.0)
        self.status.configure(text='Preparing build folder…', fg=MUTED)
        self.cancel.pack(side='right', padx=(14, 0))
        def stage():
            try: folder, copied = library.stage_folder(snap['files'])
            except (OSError, ValueError) as exc: self.q.put(('staged', (snap, None, None, exc)))
            else: self.q.put(('staged', (snap, folder, copied, None)))
        threading.Thread(target=stage, daemon=True).start()
        return True

    def _launch_build(self, snap, folder, copied):
        mods = (snap['mods_active'] or next((d for d in (Path(folder) / 'mods', Path(snap['files'][0]).parent / 'mods') if d.is_dir()), None)) if snap['mods_enabled'] else None
        cmd = build_cli_args(
            folder, keys=snap['keys'], is_nup=snap['is_nup'], out=snap['out'], split=snap['split'], iml=snap['iml'],
            app_name=snap['app_name'], lang=snap['lang'], bundle_id=snap['bundle_id'],
            show_fps=snap['show_fps'], icon=snap['icon'],
            mods_dir=str(mods) if mods else '', pso_ios_min=snap['pso_ios_min'],
            clean_obj=snap['clean_obj'],
        )
        self.clean_obj_var.set(False)
        self._clear_log()
        self._write(f'Game input  {folder}\n', 'dim')
        if copied: self._write(f'Copied (another drive, no hard link possible): {", ".join(copied)}\n', 'dim')
        self.out_ipa, self.cap_info, self.started, self.warn = None, None, time.time(), []
        env = dict(os.environ, PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
        env['NXW_MODS_ENABLED'] = '1' if snap['mods_enabled'] else '0'
        env['NXW_ACHIEVEMENTS'] = '1' if snap['achievements'] else '0'
        if mods: env['NXW_MODS_DIR'] = str(mods); self._write(f'Mods  {mods}\n', 'dim')
        popen_kw = {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)} if os.name == 'nt' else {'start_new_session': True}
        try:
            self.proc = subprocess.Popen(cmd, cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                                         text=True, encoding='utf-8', errors='replace', bufsize=1, **popen_kw)
        except OSError as e: messagebox.showerror('Cannot start the build', str(e)); self.proc = None; return False
        self.result.pack_forget(); self.cap_card.pack_forget()
        self.current, self.stages, self.queued_job, self.cancelled = snap['game'], [], snap['queued'], False
        self._queue_label()
        self.btn.set('running', 'Starting…', 0.0); self.status.configure(text='', fg=MUTED)
        self.cancel.pack(side='right', padx=(14, 0))
        threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()
        return True

    def _staged(self, snap, folder, copied, exc):
        self.staging = False
        if self.cancelled:
            self.cancel.pack_forget()
            self.running_queue = False
            self.current, self.queued_job, self.cancelled = None, False, False
            self._refresh()
            self.status.configure(text='Build cancelled.', fg=BAD)
            return
        if exc is not None:
            self.cancel.pack_forget()
            if snap['queued']:
                self.running_queue = False
                self.live.configure(text='Queue paused. Check the first game and resume.')
            self.current, self.queued_job = None, False
            self._refresh()
            self.status.configure(text='', fg=MUTED)
            messagebox.showerror('Game files', str(exc))
            return
        if not self._launch_build(snap, folder, copied):
            self.cancel.pack_forget()
            if snap['queued']:
                self.running_queue = False
                self.live.configure(text='Queue paused. Check the first game and resume.')
            self.current, self.queued_job = None, False
            self._refresh()

    def _reader(self, p):
        for line in p.stdout:
            line = line.rstrip('\n')
            try: ev = json.loads(line) if line.startswith('{') else None
            except ValueError: ev = None
            self.q.put(('ev', ev) if isinstance(ev, dict) else ('line', line))
        self.q.put(('exit', p.wait()))

    def _cancel(self):
        self.running_queue = False
        if self.proc and self.proc.poll() is None:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/PID', str(self.proc.pid), '/T', '/F'], capture_output=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            else:
                try: os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                except OSError: self.proc.terminate()
            self._write('Cancelled.\n', 'red'); self.cancelled = True
        elif self.staging:
            self.cancelled = True
            self.status.configure(text='Cancelling staging…', fg=MUTED)
            self._write('Cancelled.\n', 'red')

    def _pump(self):
        try:
            while True:
                kind, v = self.q.get_nowait()
                if kind == 'ev': self._event(v)
                elif kind == 'line':
                    if v.strip():
                        cap = parse_capture_ipa(v)
                        if cap: self.cap_info = cap
                        if self.proc and ('[RED]' in v or 'Error' in v): self.warn.append(v.strip())
                        self._write(v + '\n', 'red' if '[RED]' in v or 'Traceback' in v or 'Error' in v else None)
                elif kind == 'staged': self._staged(*v)
                elif kind == 'cache':
                    w, fn = v
                    if w.winfo_exists(): w.after(0, fn)
                elif kind == 'exit': self._done(v)
                elif kind == 'doctor': self._doctor_done(v)
                elif kind == 'updates': self._update_result(*v)
                elif kind == 'maintenance':
                    self.maintenance = False
                    self._write('Setup complete.\n' if not v else f'Setup needs attention (exit {v}). See details above.\n', 'ok' if not v else 'red')
                    import importlib, toolchain
                    importlib.invalidate_caches()
                    toolchain._TOOL_CACHE.clear()
                    toolchain._VULKAN_CACHE = None
                    self._recheck_doctor()
        except queue.Empty: pass
        self.after(80, self._pump)

    def _stage_text(self, k, name, step=''):
        nice = STAGE_NAMES.get(name, name[:1].upper() + name[1:])
        return f'{nice}' + (f'  ·  {step}' if step else '') + f'      {k}/{self.n}'

    def _event(self, ev):
        e = ev.get('ev')
        if e == 'game':
            for field in ('name', 'title_id', 'version', 'build'):
                if ev.get(field): self.current[field] = ev[field]
            if ev.get('icon'): self.current['cover'] = ev['icon']
        elif e == 'stage':
            k, self.n = ev.get('k', 0), max(ev.get('n', 1), 1); self.k = k
            self.btn.set('running', self._stage_text(k, ev.get('name', ''), ev.get('step', '')), (k - 1) / self.n); self.status.configure(text='')
        elif e == 'step':
            self.btn.set('running', self._stage_text(ev.get('k', 1), ev.get('name', ''), ev.get('step', '')))
        elif e == 'progress':
            k, f = ev.get('k', 1), ev.get('frac')
            if f is not None: self.btn.set('running', frac=(k - 1 + f) / self.n)
            parts = []
            if ev.get('done') is not None:
                d, t, u = ev['done'], ev.get('total'), ev.get('unit') or ''
                parts.append((human(d) + (f' of {human(t)}' if t else '')) if u == 'B' else f'{d:,}' + (f' of {t:,}' if t else '') + (f' {u}' if u else ''))
            if ev.get('eta'): parts.append(f'about {int(ev["eta"]) // 60}:{int(ev["eta"]) % 60:02d} left')
            if ev.get('note'): parts.append(ev['note'])
            self.status.configure(text='   ·   '.join(parts))
        elif e == 'stage_end':
            ok = ev.get('ok', True)
            self.stages.append(dict(name=ev.get('name', ''), seconds=float(ev.get('elapsed') or 0),
                                    reused='reused' in (ev.get('summary') or ''), ok=ok))
            self._write(f'{"✓" if ok else "✗"}  {ev.get("name", "")}', 'ok' if ok else 'red')
            self._write(f'   {ev.get("elapsed", 0):.0f} s' + (f' · {ev["summary"]}' if ev.get('summary') else '') + '\n', 'dim')
            self.btn.set('running', frac=ev.get('k', 0) / self.n)
        elif e == 'say':
            msg = ev.get('msg', '')
            if msg.startswith('work folder (') and '): ' in msg:
                self.current['build'] = msg.split('): ', 1)[1]
            m = re.search(r'done: (.+?\.ipa)\b', msg)
            if m: self.out_ipa = m.group(1)
            cap = parse_capture_ipa(msg)
            if cap: self.cap_info = cap
            if '[RED]' in msg: self.warn.append(msg.split('[RED]', 1)[1].strip())
            self._write(msg + '\n', 'red' if '[RED]' in msg else 'dim')

    def _done(self, rc):
        self.proc = None; self.cancel.pack_forget()
        took = time.time() - self.started
        capture = self.cap_info and Path(self.cap_info[0]).is_file()
        status = ('Cancelled' if self.cancelled else 'Ready' if rc == 0 and self.out_ipa
                  else 'Capture' if capture else 'Failed')
        output = self.out_ipa if status == 'Ready' else self.cap_info[0] if status == 'Capture' else ''
        if status == 'Failed':
            self.current['error'] = self.warn[-1][:500] if self.warn else f'Builder exit {rc}. Check the stage logs.'
        try:
            self.library.finish(self.current, status, took, self.stages, output, self.queued_job)
        except OSError as exc:
            self.running_queue = False
            messagebox.showerror('Build history', str(exc))
        self.live.configure(text=f'{self.current["name"]}   ·   {status}   ·   {duration(took)}')
        self.current, self.queued_job = None, False
        self._queue_label()
        if self.running_queue: self.after_idle(self._next)
        if status == 'Ready':
            self.btn.set('done', 'Build again'); self.btn.frac = 0
            self.status.configure(text=f'Finished in {int(took) // 60}:{int(took) % 60:02d}' + (f'   ·   {len(self.warn)} warning(s), see details' if self.warn else ''),
                                  fg=MUTED)
            data = Path(self.out_ipa).with_name(Path(self.out_ipa).stem + '-data')
            if self.split and data.is_dir():
                self.res_path.configure(text=f'{self.out_ipa}\n{data}')
                self.res_hint.configure(text="Install the IPA with Sideloadly, then copy the data folder into the app's Documents\n(Apple Devices app > Files, or the Files app). README.txt inside it explains.")
            else:
                self.res_path.configure(text=self.out_ipa); self.res_hint.configure(text='Sign and install it with Sideloadly.')
            self.result.pack(fill='x', pady=(14, 0), before=self.det if self.details else None)
            self._write(f'\nIPA ready  →  {self.out_ipa}\n', 'ok')
            self.after_idle(self._fit_all)
        elif status == 'Capture':
            cap_ipa, dev_dir, dst_dir = self.cap_info
            self._refresh()
            self.status.configure(text=f'Capture IPA ready in {int(took) // 60}:{int(took) % 60:02d} — capture shaders on your iPhone, then press Build IPA again', fg=PINK_HI)
            self.cap_path.configure(text=cap_ipa)
            if dev_dir and dst_dir:
                self.cap_hint.configure(text=f'1) Sideload the capture IPA and run to the title screen (~1 min; blank screen is expected).\n2) Copy "{dev_dir}" to {dst_dir}.\n3) Press Build IPA again.')
            else:
                self.cap_hint.configure(text='Sideload the capture IPA, copy the captured shader folder beside your game files, then press Build IPA again.')
            self.cap_card.pack(fill='x', pady=(14, 0), before=self.det if self.details else None)
            self._write(f'\nCapture IPA ready  →  {cap_ipa}\n', 'pink')
            self.after_idle(self._fit_all)
            self.cancelled = False
        else:
            self._refresh()
            last = self.warn[-1] if self.warn else ''
            self.status.configure(text=('Build stopped: ' + last[:140] + ('…' if len(last) > 140 else '')) if last else ('Build stopped. See details.' if rc else 'Finished, but the log named no IPA.'), fg=BAD)
            if rc and not getattr(self, 'cancelled', False):
                self._write(f'\nThe build stopped (exit code {rc}). Each stage\'s full log is in <TitleID>_build\\logs next to the game files.\n', 'red')
                if not self.details: self._toggle_details()
            self.cancelled = False

    def _doctor_done(self, results):
        self.doctor_results = results
        self._render_doctor_dialog()
        bad = [r for r in results if r.get('required', True) and not r.get('ok')]
        if not bad: self._pill('All tools ready', OK); return
        self._pill(f'{len(bad)} tool{"s" if len(bad) != 1 else ""} missing', BAD)
        self._write('Missing tools (click the status pill or run python win\\doctor.py):\n', 'red')
        for r in bad: self._write(f'  • {r["name"]}' + (f' — {r["how"]}' if r.get('how') else '') + '\n', 'red')
        if not self.details: self._toggle_details()

    def _reveal_in_folder(self, path):
        if not (path and Path(path).exists()): return
        p = Path(path)
        if os.name == 'nt':
            subprocess.run(['explorer', '/select,', str(p)])
        else:
            opener = shutil.which('xdg-open') or shutil.which('open')
            if opener: subprocess.Popen([opener, str(p.parent)])

    def _open_out(self):
        self._reveal_in_folder(self.out_ipa)

    def _open_capture(self):
        if self.cap_info:
            self._reveal_in_folder(self.cap_info[0])

    def _write(self, text, tag=None):
        self.log.configure(state='normal'); self.log.insert('end', text, tag); self.log.see('end'); self.log.configure(state='disabled')

    def _clear_log(self):
        self.log.configure(state='normal'); self.log.delete('1.0', 'end'); self.log.configure(state='disabled')

    def _close(self):
        if self.maintenance:
            messagebox.showinfo('Setup running', 'Let setup finish before closing the builder.'); return
        if (self.proc and self.proc.poll() is None) or self.staging:
            if not messagebox.askyesno('Build running', 'Stop the build and close?'): return
            self._cancel()
        self._save_prefs()
        self.destroy()


if __name__ == '__main__':
    try:
        import ctypes; ctypes.windll.shcore.SetProcessDpiAwareness(1)   # sharp text on scaled displays
    except Exception: pass
    App().mainloop()

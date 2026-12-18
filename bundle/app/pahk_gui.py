# -*- coding: utf-8 -*-
"""
PAHK PDF 後處理工具 — 視窗介面

  pythonw pahk_gui.py              開啟視窗
  pythonw pahk_gui.py --start      開啟並立即開始監控
  pythonw pahk_gui.py --minimized  縮到右下角系統匣（配合 --start 用於開機自動啟動）
"""
import argparse, csv, datetime, os, queue, subprocess, sys, threading, time, traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pahk_tool as core            # 先載入核心（會設定 DLL 路徑），再載入 tkinter
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

try:
    import pystray
    from PIL import Image, ImageDraw
    HAS_TRAY = True
except Exception:
    HAS_TRAY = False

ROOT = core.ROOT_DIR
CONFIG = os.path.join(ROOT, 'config.ini')
APP_NAME = 'PAHK PDF 後處理工具'
SHORTCUT_NAME = 'PAHK PDF 後處理工具.lnk'
FOLDER_KEYS = [('input', 'Kofax 匯出資料夾（輸入）'), ('output', '最終 PDF 資料夾（輸出）'),
               ('done', '已處理原檔資料夾'), ('error', '錯誤檔案資料夾'), ('log', '處理記錄資料夾')]


# ====================================================================== 設定檔（保留註解，逐行修改）
def set_ini_values(path, section, values):
    with open(path, encoding='utf-8-sig') as f:
        lines = f.read().splitlines()
    out, cur, done = [], None, set()
    sec_start = None
    for line in lines:
        s = line.strip()
        if s.startswith('[') and s.endswith(']'):
            if cur == section:                          # 本節結束前補上未出現的鍵
                out.extend(f'{k} = {v}' for k, v in values.items() if k not in done)
                done.update(values)
            cur = s[1:-1]
            out.append(line)
            continue
        if cur == section and '=' in s and not s.startswith(';'):
            k = s.split('=', 1)[0].strip()
            if k in values:
                pad = line[:len(line) - len(line.lstrip())]
                out.append(f'{pad}{k} = {values[k]}')
                done.add(k)
                continue
        out.append(line)
    if cur == section:
        out.extend(f'{k} = {v}' for k, v in values.items() if k not in done)
        done.update(values)
    if section not in [l.strip()[1:-1] for l in lines if l.strip().startswith('[')]:
        out += ['', f'[{section}]'] + [f'{k} = {v}' for k, v in values.items()]
    with open(path, 'w', encoding='utf-8', newline='\r\n') as f:
        f.write('\n'.join(out) + '\n')


# ====================================================================== 單一執行個體
class SingleInstance:
    def __init__(self, path):
        self.f = open(path, 'a+')
        try:
            if os.name == 'nt':
                import msvcrt
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.ok = True
        except OSError:
            self.ok = False


# ====================================================================== 捷徑
def startup_dir():
    return os.path.join(os.environ.get('APPDATA', ''), r'Microsoft\Windows\Start Menu\Programs\Startup')


def desktop_dir():
    return os.path.join(os.environ.get('USERPROFILE', ''), 'Desktop')


def make_shortcut(lnk, args):
    target = os.path.join(ROOT, 'runtime', 'pythonw.exe')
    script = os.path.join(ROOT, 'app', 'pahk_gui.py')
    icon = os.path.join(ROOT, 'app', 'pahk.ico')
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:PAHK_LNK);"
          "$s.TargetPath=$env:PAHK_TARGET;$s.Arguments=$env:PAHK_ARGS;"
          "$s.WorkingDirectory=$env:PAHK_ROOT;"
          "if(Test-Path $env:PAHK_ICON){$s.IconLocation=$env:PAHK_ICON};$s.Save()")
    env = dict(os.environ, PAHK_LNK=lnk, PAHK_TARGET=target, PAHK_ARGS=f'"{script}" {args}'.strip(),
               PAHK_ROOT=ROOT, PAHK_ICON=icon)
    subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', ps],
                   env=env, check=True, capture_output=True,
                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def open_path(p):
    os.makedirs(p, exist_ok=True)
    if os.name == 'nt':
        os.startfile(p)
    else:
        subprocess.Popen(['xdg-open', p])


# ====================================================================== 監控執行緒
class Watcher(threading.Thread):
    def __init__(self, q, once=False):
        super().__init__(daemon=True)
        self.q, self.once, self.stop = q, once, threading.Event()

    def run(self):
        self.q.put(('state', 'running' if not self.once else 'once'))
        try:
            while not self.stop.is_set():
                cp = core.load_config(CONFIG)
                stable = 0 if self.once else cp.getint('watch', 'stable_seconds', fallback=20)
                core.run_once(cp, stable_seconds=stable, stop=self.stop,
                              on_event=lambda kind, row: self.q.put((kind, row)))
                if self.once:
                    break
                self.q.put(('tick', None))
                self.stop.wait(cp.getint('watch', 'interval_seconds', fallback=30))
        except Exception as e:
            self.q.put(('fatal', f'{e}\n{traceback.format_exc()}'))
        self.q.put(('state', 'stopped'))


# ====================================================================== 主視窗
class App:
    def __init__(self, args):
        self.args = args
        self.q = queue.Queue()
        self.watcher = None
        self.rows = {}                        # 檔名 -> treeview item
        self.ok_count = self.err_count = self.page_count = 0
        self.tray = None
        self.state = 'stopped'

        self.root = tk.Tk()
        self.root.title(f'{APP_NAME} v{core.VERSION}')
        self.root.geometry('980x600')
        self.root.minsize(820, 480)
        ico = os.path.join(ROOT, 'app', 'pahk.ico')
        if os.name == 'nt' and os.path.exists(ico):
            self.root.iconbitmap(ico)
        style = ttk.Style()
        if 'vista' in style.theme_names():
            style.theme_use('vista')
        default_font = ('Microsoft JhengHei UI', 10) if os.name == 'nt' else ('TkDefaultFont', 10)
        style.configure('.', font=default_font)
        style.configure('Treeview', rowheight=24, font=default_font)
        style.configure('Treeview.Heading', font=(default_font[0], 10, 'bold'))
        style.configure('Big.TLabel', font=(default_font[0], 14, 'bold'))

        nb = ttk.Notebook(self.root)
        nb.pack(fill='both', expand=True, padx=8, pady=8)
        self.tab_status = ttk.Frame(nb, padding=10)
        self.tab_settings = ttk.Frame(nb, padding=10)
        nb.add(self.tab_status, text='  處理狀態  ')
        nb.add(self.tab_settings, text='  設定  ')
        self.build_status()
        self.build_settings()

        self.root.protocol('WM_DELETE_WINDOW', self.on_close)
        self.load_today()
        self.update_counts()
        self.root.after(300, self.poll)
        if HAS_TRAY:
            try:
                self.start_tray()
            except Exception:
                self.tray = None
        if args.start:
            self.start_watch()
        if args.minimized and self.tray:
            self.root.withdraw()

    # ------------------------------------------------------------------ 介面：狀態頁
    def build_status(self):
        t = self.tab_status
        top = ttk.Frame(t)
        top.pack(fill='x')
        self.lbl_state = tk.Label(top, text='●  已停止', fg='#777777', font=('Microsoft JhengHei UI', 15, 'bold'))
        self.lbl_state.pack(side='left')
        self.lbl_counts = ttk.Label(top, text='', style='Big.TLabel')
        self.lbl_counts.pack(side='right')

        self.lbl_folder = ttk.Label(t, text='')
        self.lbl_folder.pack(fill='x', pady=(4, 8))

        bar = ttk.Frame(t)
        bar.pack(fill='x', pady=(0, 8))
        self.btn_start = ttk.Button(bar, text='▶ 開始監控', command=self.start_watch)
        self.btn_stop = ttk.Button(bar, text='■ 停止監控', command=self.stop_watch, state='disabled')
        self.btn_once = ttk.Button(bar, text='立即處理一次', command=self.run_once)
        for b in (self.btn_start, self.btn_stop, self.btn_once):
            b.pack(side='left', padx=(0, 6))
        for text, key in (('打開記錄', 'log'), ('打開錯誤資料夾', 'error'), ('打開輸出資料夾', 'output')):
            ttk.Button(bar, text=text, command=lambda k=key: self.open_folder(k)).pack(side='right', padx=(6, 0))

        cols = ('time', 'file', 'pages', 'status', 'seconds', 'message')
        heads = ('時間', '檔案', '頁數', '狀態', '耗時（秒）', '備註')
        widths = (140, 330, 60, 80, 90, 260)
        frame = ttk.Frame(t)
        frame.pack(fill='both', expand=True)
        self.tree = ttk.Treeview(frame, columns=cols, show='headings')
        for c, h, w in zip(cols, heads, widths):
            self.tree.heading(c, text=h)
            self.tree.column(c, width=w, anchor='center' if c in ('pages', 'status', 'seconds') else 'w')
        sb = ttk.Scrollbar(frame, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side='left', fill='both', expand=True)
        sb.pack(side='right', fill='y')
        self.tree.tag_configure('ERROR', foreground='#C62828')
        self.tree.tag_configure('RUN', foreground='#1565C0')
        self.tree.bind('<Double-1>', self.on_double)

        self.lbl_msg = ttk.Label(t, text='雙擊清單中的檔案可打開輸出 PDF；錯誤檔案會打開錯誤說明。')
        self.lbl_msg.pack(fill='x', pady=(6, 0))
        self.refresh_folder_label()

    # ------------------------------------------------------------------ 介面：設定頁
    def build_settings(self):
        t = self.tab_settings
        cp = core.load_config(CONFIG)
        self.var_folders = {}
        box = ttk.LabelFrame(t, text='資料夾', padding=8)
        box.pack(fill='x')
        for i, (key, label) in enumerate(FOLDER_KEYS):
            ttk.Label(box, text=label).grid(row=i, column=0, sticky='w', pady=3)
            v = tk.StringVar(value=cp.get('folders', key, fallback=''))
            self.var_folders[key] = v
            ttk.Entry(box, textvariable=v, width=70).grid(row=i, column=1, sticky='we', padx=6)
            ttk.Button(box, text='瀏覽…', command=lambda v=v: self.browse(v)).grid(row=i, column=2)
        box.columnconfigure(1, weight=1)

        box2 = ttk.LabelFrame(t, text='處理', padding=8)
        box2.pack(fill='x', pady=8)
        self.var_ocr = tk.BooleanVar(value=core.cfg_bool(cp, 'ocr', 'enabled', True))
        self.var_cover = tk.BooleanVar(value=core.cfg_bool(cp, 'cover', 'enabled', True))
        ttk.Checkbutton(box2, text='由本工具做繁簡 OCR（Kofax 匯出時請關閉 OCR）', variable=self.var_ocr).grid(row=0, column=0, columnspan=3, sticky='w')
        ttk.Checkbutton(box2, text='加入封面', variable=self.var_cover).grid(row=1, column=0, columnspan=3, sticky='w')
        ttk.Label(box2, text='封面第一行').grid(row=2, column=0, sticky='w', pady=3)
        self.var_line1 = tk.StringVar(value=cp.get('cover', 'line1', fallback=''))
        ttk.Entry(box2, textvariable=self.var_line1, width=50).grid(row=2, column=1, sticky='w', padx=6)
        ttk.Label(box2, text='封面標題').grid(row=3, column=0, sticky='w', pady=3)
        self.var_title = tk.StringVar(value=cp.get('cover', 'title', fallback=''))
        ttk.Entry(box2, textvariable=self.var_title, width=50).grid(row=3, column=1, sticky='w', padx=6)
        ttk.Label(box2, text='同時處理頁數（0 = 自動）').grid(row=4, column=0, sticky='w', pady=3)
        self.var_workers = tk.StringVar(value=cp.get('ocr', 'workers', fallback='0'))
        ttk.Spinbox(box2, from_=0, to=16, textvariable=self.var_workers, width=6).grid(row=4, column=1, sticky='w', padx=6)
        ttk.Label(box2, text='封面欄位及其他進階設定請用記事本修改 config.ini',
                  foreground='#666666').grid(row=5, column=0, columnspan=3, sticky='w', pady=(6, 0))

        box3 = ttk.LabelFrame(t, text='啟動', padding=8)
        box3.pack(fill='x')
        self.var_auto = tk.BooleanVar(value=os.path.exists(os.path.join(startup_dir(), SHORTCUT_NAME)))
        ttk.Checkbutton(box3, text='開機（登入 Windows）時自動啟動並開始監控', variable=self.var_auto,
                        command=self.toggle_autostart).pack(side='left')
        ttk.Button(box3, text='建立桌面捷徑', command=self.desktop_shortcut).pack(side='right')
        ttk.Button(box3, text='自我測試', command=self.selftest).pack(side='right', padx=6)

        bar = ttk.Frame(t)
        bar.pack(fill='x', pady=10)
        ttk.Button(bar, text='儲存設定', command=self.save_settings).pack(side='right')
        ttk.Button(bar, text='用記事本打開 config.ini', command=lambda: subprocess.Popen(['notepad', CONFIG]) if os.name == 'nt' else None).pack(side='right', padx=6)

    # ------------------------------------------------------------------ 動作
    def browse(self, var):
        p = filedialog.askdirectory(initialdir=var.get() or 'C:\\')
        if p:
            var.set(os.path.normpath(p))

    def save_settings(self):
        try:
            w = int(self.var_workers.get() or 0)
        except ValueError:
            messagebox.showerror(APP_NAME, '同時處理頁數必須是數字'); return
        set_ini_values(CONFIG, 'folders', {k: v.get().strip() for k, v in self.var_folders.items()})
        set_ini_values(CONFIG, 'ocr', {'enabled': 'yes' if self.var_ocr.get() else 'no', 'workers': str(w)})
        set_ini_values(CONFIG, 'cover', {'enabled': 'yes' if self.var_cover.get() else 'no',
                                         'line1': self.var_line1.get().strip(), 'title': self.var_title.get().strip()})
        for k, v in self.var_folders.items():
            if v.get().strip():
                os.makedirs(v.get().strip(), exist_ok=True)
        self.refresh_folder_label()
        messagebox.showinfo(APP_NAME, '設定已儲存。監控中的話，下一輪檢查會自動使用新設定。')

    def toggle_autostart(self):
        lnk = os.path.join(startup_dir(), SHORTCUT_NAME)
        try:
            if self.var_auto.get():
                make_shortcut(lnk, '--start --minimized')
            elif os.path.exists(lnk):
                os.remove(lnk)
        except Exception as e:
            self.var_auto.set(os.path.exists(lnk))
            messagebox.showerror(APP_NAME, f'設定開機自動啟動失敗：{e}')

    def desktop_shortcut(self):
        try:
            make_shortcut(os.path.join(desktop_dir(), SHORTCUT_NAME), '')
            messagebox.showinfo(APP_NAME, '已在桌面建立捷徑。')
        except Exception as e:
            messagebox.showerror(APP_NAME, f'建立捷徑失敗：{e}')

    def selftest(self):
        def work():
            import io, contextlib
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                try:
                    rc = core.selftest(core.load_config(CONFIG))
                except Exception as e:
                    print(e); rc = 1
            self.q.put(('selftest', (rc, buf.getvalue())))
        self.lbl_msg.config(text='自我測試進行中…')
        threading.Thread(target=work, daemon=True).start()

    def open_folder(self, key):
        open_path(core.load_config(CONFIG).get('folders', key))

    def refresh_folder_label(self):
        cp = core.load_config(CONFIG)
        self.lbl_folder.config(text=f'監控資料夾：{cp.get("folders", "input")}　→　輸出：{cp.get("folders", "output")}')

    def start_watch(self):
        if self.watcher and self.watcher.is_alive():
            return
        self.watcher = Watcher(self.q)
        self.watcher.start()

    def stop_watch(self):
        if self.watcher:
            self.watcher.stop.set()
            self.lbl_msg.config(text='正在停止（如有檔案處理中，會處理完才停）…')

    def run_once(self):
        if self.watcher and self.watcher.is_alive():
            messagebox.showinfo(APP_NAME, '監控中會自動處理，不需要再按。'); return
        self.watcher = Watcher(self.q, once=True)
        self.watcher.start()

    def on_double(self, _e):
        sel = self.tree.selection()
        if not sel:
            return
        vals = self.tree.item(sel[0], 'values')
        cp = core.load_config(CONFIG)
        name = os.path.splitext(vals[1])[0] + '.pdf'
        if vals[3] == '錯誤':
            p = os.path.join(cp.get('folders', 'error'), vals[1] + '.error.txt')
        else:
            p = os.path.join(cp.get('folders', 'output'), name)
        if os.path.exists(p) and os.name == 'nt':
            os.startfile(p)

    # ------------------------------------------------------------------ 清單
    def add_row(self, row, running=False):
        status = {'OK': '完成', 'ERROR': '錯誤'}.get(row.get('status'), '處理中' if running else row.get('status', ''))
        vals = (row.get('time', ''), row.get('file', ''), row.get('pages', ''), status,
                row.get('seconds', ''), row.get('message', ''))
        tag = 'RUN' if running else ('ERROR' if row.get('status') == 'ERROR' else '')
        key = (row.get('file'), row.get('time'))
        if key in self.rows and self.tree.exists(self.rows[key]):
            self.tree.item(self.rows[key], values=vals, tags=(tag,))
        else:
            self.rows[key] = self.tree.insert('', 0, values=vals, tags=(tag,))

    def load_today(self):
        cp = core.load_config(CONFIG)
        p = os.path.join(cp.get('folders', 'log'), f'process_log_{datetime.date.today():%Y%m%d}.csv')
        if not os.path.exists(p):
            return
        with open(p, encoding='utf-8-sig') as f:
            for row in csv.DictReader(f):
                self.add_row(row)
                self.count(row)

    def count(self, row):
        if row.get('status') == 'OK':
            self.ok_count += 1
            try:
                self.page_count += int(row.get('pages') or 0)
            except ValueError:
                pass
        elif row.get('status') == 'ERROR':
            self.err_count += 1

    def update_counts(self):
        self.lbl_counts.config(text=f'今日：完成 {self.ok_count} 份　{self.page_count} 頁　錯誤 {self.err_count} 份')
        self.update_tray()

    # ------------------------------------------------------------------ 事件迴圈
    def poll(self):
        try:
            while True:
                kind, data = self.q.get_nowait()
                if kind == 'state':
                    self.set_state(data)
                elif kind == 'start':
                    self.add_row(data, running=True)
                    self.lbl_msg.config(text=f'處理中：{data["file"]}')
                elif kind == 'done':
                    self.add_row(data)
                    self.count(data)
                    self.update_counts()
                    self.lbl_msg.config(text=f'{data["file"]}：{"完成" if data["status"] == "OK" else "錯誤 " + data.get("message", "")}')
                    if data['status'] == 'ERROR' and self.tray:
                        self.tray.notify(f'{data["file"]} 處理失敗：{data.get("message", "")}', APP_NAME)
                elif kind == 'tick':
                    self.lbl_msg.config(text=f'最後檢查：{datetime.datetime.now():%H:%M:%S}')
                elif kind == 'fatal':
                    self.lbl_msg.config(text='監控發生錯誤，已停止')
                    messagebox.showerror(APP_NAME, data)
                elif kind == 'selftest':
                    rc, out = data
                    self.lbl_msg.config(text='自我測試完成')
                    (messagebox.showinfo if rc == 0 else messagebox.showerror)(APP_NAME, out)
                elif kind == 'show':
                    self.show()
                elif kind == 'quit':
                    self.quit()
                    return
                elif kind == 'call':
                    data()
        except queue.Empty:
            pass
        self.root.after(300, self.poll)

    def set_state(self, s):
        self.state = s
        if s == 'running':
            self.lbl_state.config(text='●  監控中', fg='#2E7D32')
            self.btn_start.config(state='disabled'); self.btn_stop.config(state='normal')
            self.btn_once.config(state='disabled')
        elif s == 'once':
            self.lbl_state.config(text='●  處理中', fg='#1565C0')
            for b in (self.btn_start, self.btn_once):
                b.config(state='disabled')
        else:
            self.lbl_state.config(text='●  已停止', fg='#777777')
            self.btn_start.config(state='normal'); self.btn_stop.config(state='disabled')
            self.btn_once.config(state='normal')
            self.lbl_msg.config(text='已停止監控')
        self.update_tray()

    # ------------------------------------------------------------------ 系統匣
    def tray_image(self):
        color = '#C62828' if self.err_count else ('#2E7D32' if self.state in ('running', 'once') else '#9E9E9E')
        img = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((4, 4, 60, 60), radius=12, fill=color)
        d.rectangle((18, 14, 46, 50), fill='white')
        for y in (22, 30, 38):
            d.line((23, y, 41, y), fill=color, width=3)
        return img

    def start_tray(self):
        post = lambda kind, data=None: (lambda icon, item: self.q.put((kind, data)))
        menu = pystray.Menu(
            pystray.MenuItem('顯示視窗', post('show'), default=True),
            pystray.MenuItem('開始監控', post('call', self.start_watch)),
            pystray.MenuItem('停止監控', post('call', self.stop_watch)),
            pystray.MenuItem('打開輸出資料夾', post('call', lambda: self.open_folder('output'))),
            pystray.MenuItem('打開錯誤資料夾', post('call', lambda: self.open_folder('error'))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem('結束程式', post('quit')))
        self.tray = pystray.Icon('pahk', self.tray_image(), APP_NAME, menu)
        self.tray.run_detached()

    def update_tray(self):
        if not self.tray:
            return
        state = {'running': '監控中', 'once': '處理中'}.get(self.state, '已停止')
        self.tray.icon = self.tray_image()
        self.tray.title = f'{APP_NAME}：{state}｜今日完成 {self.ok_count}，錯誤 {self.err_count}'[:120]

    # ------------------------------------------------------------------ 視窗
    def show(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def on_close(self):
        if self.tray:
            self.root.withdraw()
            if self.state == 'running':
                self.tray.notify('程式仍在右下角繼續監控。要結束請在圖示按右鍵 →「結束程式」。', APP_NAME)
        else:
            self.quit()

    def quit(self):
        if self.state in ('running', 'once'):
            self.show()
        if self.state in ('running', 'once') and not messagebox.askyesno(APP_NAME, '結束程式會停止監控，確定？'):
            return
        if self.watcher:
            self.watcher.stop.set()
        if self.tray:
            self.tray.stop()
        self.root.destroy()


# ====================================================================== 測試（CI 用）
def gui_test(app, out_png, wait_file):
    """開始監控 → 等待輸出 → 截圖 → 結束"""
    cp = core.load_config(CONFIG)
    target = os.path.join(cp.get('folders', 'output'), wait_file)
    t0 = time.time()

    def check():
        if os.path.exists(target) and app.ok_count and time.time() - t0 > 3 or time.time() - t0 > 150:
            app.root.update()
            app.root.after(1500, snap)
        else:
            app.root.after(1000, check)

    def snap():
        from PIL import ImageGrab
        app.root.update()
        x, y = app.root.winfo_rootx(), app.root.winfo_rooty()
        w, h = app.root.winfo_width(), app.root.winfo_height()
        ImageGrab.grab((x - 8, y - 32, x + w + 8, y + h + 8)).save(out_png)
        ok = os.path.exists(target)
        print('GUI_TEST', 'OK' if ok else 'FAIL', app.ok_count, app.err_count, flush=True)
        app.state = 'stopped'
        app.quit()
        os._exit(0 if ok else 1)

    app.root.after(1000, check)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--start', action='store_true')
    ap.add_argument('--minimized', action='store_true')
    ap.add_argument('--gui-test', metavar='PNG')
    ap.add_argument('--wait-file', default='')
    a = ap.parse_args()
    import tempfile
    lock = SingleInstance(os.path.join(tempfile.gettempdir(), 'pahk_gui.lock'))
    if not lock.ok:
        r = tk.Tk(); r.withdraw()
        messagebox.showinfo(APP_NAME, '程式已經在運行，請在右下角系統匣圖示按「顯示視窗」。')
        return
    try:
        app = App(a)
    except Exception:
        r = tk.Tk(); r.withdraw()
        messagebox.showerror(APP_NAME, traceback.format_exc())
        raise
    if a.gui_test:
        gui_test(app, a.gui_test, a.wait_file)
    app.root.mainloop()


if __name__ == '__main__':
    main()

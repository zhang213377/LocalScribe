# coding=utf-8
"""听记（LocalScribe）独立 exe 启动器源码（GUI 窗口 + 系统托盘 + 单实例唤起）。

打包命令（项目根目录执行）：
    py -3.11 -m PyInstaller --onefile --windowed --name "听记-LocalScribe" --distpath . ^
        --workpath logs\\_pyi_build --specpath logs\\_pyi_build --noconfirm ^
        --hidden-import pystray --hidden-import pystray._win32 ^
        --hidden-import PIL.Image --hidden-import PIL.ImageDraw app\\launcher.py
"""
import ctypes
import io
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

ROOT = (Path(sys.executable).parent if getattr(sys, 'frozen', False)
        else Path(__file__).resolve().parent.parent)
TITLE = '听记（LocalScribe）- 音视频转录整理系统'
MUTEX_NAME = r'Local\LocalScribe_Launcher_Mutex'
IS_WIN = os.name == 'nt'
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if IS_WIN else 0

if sys.stdout is None:
    sys.stdout = io.StringIO()
if sys.stderr is None:
    sys.stderr = io.StringIO()


# ---------- Win32 辅助 ----------
def _win32():
    if not IS_WIN:
        return None, None
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    user32.FindWindowW.restype = ctypes.c_void_p
    user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.BringWindowToTop.argtypes = [ctypes.c_void_p]
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_uint]
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    return user32, kernel32


def acquire_single_instance():
    """返回 (mutex_handle, already_running)。mutex 句柄需保持到进程结束。"""
    _, kernel32 = _win32()
    if not kernel32:
        return None, False
    handle = kernel32.CreateMutexW(None, 1, MUTEX_NAME)
    err = ctypes.get_last_error()
    return handle, err == 183  # ERROR_ALREADY_EXISTS


def find_launcher_window():
    user32, _ = _win32()
    if not user32:
        return None
    hwnd = user32.FindWindowW(None, TITLE)
    return hwnd or None


def bring_to_front(hwnd):
    if not hwnd:
        return False
    user32, _ = _win32()
    if not user32:
        return False
    SW_RESTORE = 9
    HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
    SWP_NOMOVE, SWP_NOSIZE, SWP_SHOWWINDOW = 0x0002, 0x0001, 0x0040
    user32.ShowWindow(hwnd, SW_RESTORE)
    user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
    user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    return True


def notify_already_running():
    """已有实例时唤起其窗口并提示，返回是否找到窗口。"""
    import tkinter as tk
    from tkinter import messagebox
    hwnd = find_launcher_window()
    if hwnd:
        bring_to_front(hwnd)
    root = tk.Tk()
    root.withdraw()
    root.attributes('-topmost', True)
    try:
        if hwnd:
            messagebox.showinfo(TITLE, '听记（LocalScribe）已启动，已为您打开主窗口。')
        else:
            messagebox.showinfo(TITLE, '听记（LocalScribe）已启动，将为您打开工作台页面。')
    finally:
        root.destroy()
    return bool(hwnd)


# ---------- 图标 ----------
def load_icon_image():
    from PIL import Image
    p = ROOT / 'static' / 'img' / 'app_icon.png'
    if p.is_file():
        return Image.open(str(p)).convert('RGBA')
    img = Image.new('RGBA', (128, 128), (0, 0, 0, 0))
    from PIL import ImageDraw
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([4, 4, 124, 124], radius=26, fill=(26, 58, 98, 255))
    d.rounded_rectangle([52, 24, 76, 72], radius=12, fill=(255, 255, 255, 255))
    d.arc([34, 50, 94, 98], start=0, end=180, fill=(255, 255, 255, 255), width=6)
    d.line([(64, 98), (64, 108)], fill=(255, 255, 255, 255), width=6)
    d.line([(46, 108), (82, 108)], fill=(255, 255, 255, 255), width=6)
    return img


# ---------- 通用工具 ----------
def cleanup_runtime_dirs():
    """清理 PyInstaller onefile 解压残留的 _MEIxxxxxx 目录（排除当前运行实例）。"""
    current = Path(getattr(sys, '_MEIPASS', '')).resolve() if getattr(sys, 'frozen', False) else None
    now = time.time()
    for p in ROOT.iterdir():
        if not p.is_dir() or not re.fullmatch(r'_MEI\d+', p.name):
            continue
        try:
            if current and p.resolve() == current:
                continue
            if now - p.stat().st_mtime < 120:
                continue
            shutil.rmtree(p, ignore_errors=True)
        except Exception:
            pass


def get_port():
    try:
        db = ROOT / 'data' / 'localscribe.db'
        if db.is_file():
            c = sqlite3.connect(str(db))
            r = c.execute("SELECT value FROM sys_settings WHERE key='server_port'").fetchone()
            c.close()
            if r:
                return int(r[0])
    except Exception:
        pass
    return 18768


def port_listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex(('127.0.0.1', port)) == 0


def find_python():
    """定位 Python 3.11 解释器可执行文件，避免 py.exe 启动器产生控制台黑窗。"""
    for cmd in (['py', '-3.11'], ['py', '-3'], ['python']):
        try:
            r = subprocess.run(
                cmd + ['-c', 'import sys; assert sys.version_info[:2] == (3, 11); print(sys.executable)'],
                capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW)
            if r.returncode == 0:
                exe = (r.stdout or '').strip().splitlines()[-1:] or []
                if exe and Path(exe[0]).is_file():
                    return [exe[0]]
                return cmd
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
    return None


def kill_tree(proc):
    try:
        import psutil
        parent = psutil.Process(proc.pid)
        for c in parent.children(recursive=True):
            try:
                c.kill()
            except Exception:
                pass
    except Exception:
        pass
    try:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def kill_project_workers():
    """退出时兜底清理本项目派生的 server / worker 子进程。"""
    try:
        import psutil
        here = str(ROOT).lower()
        keys = ('app\\server.py', 'app/asr_worker.py', 'app\\asr_worker.py',
                'app/llm_worker.py', 'app\\llm_worker.py',
                'app/api_worker.py', 'app\\api_worker.py')
        for p in psutil.process_iter(['pid', 'cmdline']):
            try:
                cl = ' '.join(p.info['cmdline'] or []).lower()
                if here in cl and p.pid != os.getpid() and any(k in cl for k in keys):
                    p.kill()
            except Exception:
                pass
    except Exception:
        pass


# ---------- GUI 启动器 ----------
class LauncherApp:
    def __init__(self, port: int):
        import tkinter as tk
        from tkinter import ttk, messagebox
        self.tk = tk
        self.messagebox = messagebox
        self.ttk = ttk
        self.root = tk.Tk()
        self.root.title(TITLE)
        self.root.geometry('720x460')
        self.root.minsize(560, 360)
        self.root.protocol('WM_DELETE_WINDOW', self.hide_to_tray)
        ico = ROOT / 'static' / 'img' / 'app_icon.ico'
        if ico.is_file():
            try:
                self.root.iconbitmap(str(ico))
            except Exception:
                pass
        self.port = port
        self.proc = None
        self.icon = None
        self.closing = False
        self.started = False
        self._build_ui()
        self._set_icon()
        self._watch_state()

    def _build_ui(self):
        tk = self.tk
        top = tk.Frame(self.root, padx=18, pady=14, bg='#f5f7fb')
        top.pack(fill='x')
        tk.Label(top, text='听记（LocalScribe）', font=('Microsoft YaHei UI', 16, 'bold'),
                 fg='#1a3a62', bg='#f5f7fb').pack(anchor='w')
        tk.Label(top, text='音视频转录整理系统 · 服务管理器', font=('Microsoft YaHei UI', 9),
                 fg='#64748b', bg='#f5f7fb').pack(anchor='w', pady=(2, 10))
        self.status_var = tk.StringVar(value='正在准备启动...')
        self.status_lbl = tk.Label(top, textvariable=self.status_var, font=('Microsoft YaHei UI', 10, 'bold'),
                                   fg='#2563eb', bg='#f5f7fb')
        self.status_lbl.pack(anchor='w')
        tk.Label(top, text=f'本机地址：http://127.0.0.1:{self.port}    局域网：http://<本机IP>:{self.port}',
                 font=('Consolas', 9), fg='#334155', bg='#f5f7fb').pack(anchor='w', pady=(6, 0))

        mid = tk.Frame(self.root)
        mid.pack(fill='both', expand=True, padx=18, pady=(8, 4))
        tk.Label(mid, text='运行日志', font=('Microsoft YaHei UI', 9, 'bold'), fg='#475569').pack(anchor='w')
        wrap = tk.Frame(mid)
        wrap.pack(fill='both', expand=True, pady=(4, 0))
        self.log_text = tk.Text(wrap, height=12, font=('Consolas', 9), bg='#0f172a', fg='#e2e8f0',
                                insertbackground='#e2e8f0', relief='flat', wrap='word')
        bar = tk.Scrollbar(wrap, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=bar.set)
        self.log_text.pack(side='left', fill='both', expand=True)
        bar.pack(side='right', fill='y')
        self.log_text.tag_configure('err', foreground='#fca5a5')

        bot = tk.Frame(self.root, padx=18, pady=12, bg='#f5f7fb')
        bot.pack(fill='x')
        self.btn_open = tk.Button(bot, text='打开工作台', width=12, command=self.open_browser,
                                  font=('Microsoft YaHei UI', 9), bg='#2563eb', fg='white',
                                  activebackground='#1d4ed8', activeforeground='white', relief='flat', cursor='hand2')
        self.btn_hide = tk.Button(bot, text='隐藏到托盘', width=12, command=self.hide_to_tray,
                                  font=('Microsoft YaHei UI', 9), relief='flat', cursor='hand2')
        self.btn_exit = tk.Button(bot, text='退出程序', width=12, command=self.quit_app,
                                  font=('Microsoft YaHei UI', 9), relief='flat', cursor='hand2')
        for b in (self.btn_open, self.btn_hide, self.btn_exit):
            b.pack(side='right', padx=(8, 0))
        tk.Label(bot, text='关闭窗口或最小化将隐藏到托盘，右键托盘图标可退出',
                 font=('Microsoft YaHei UI', 8), fg='#64748b', bg='#f5f7fb').pack(side='left')

    def _set_icon(self):
        try:
            import pystray
            menu = pystray.Menu(
                pystray.MenuItem('显示主窗口', lambda icon, item: self.show_window(), default=True),
                pystray.MenuItem('打开工作台', lambda icon, item: self.open_browser()),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem('退出', lambda icon, item: self.quit_app()),
            )
            self.icon = pystray.Icon('LocalScribe', load_icon_image(), TITLE, menu=menu)

            def _tray():
                try:
                    self.icon.run()
                except Exception:
                    pass
            threading.Thread(target=_tray, daemon=True).start()
        except Exception as e:
            self.log(f'[托盘不可用] {e}', err=True)

    def _watch_state(self):
        try:
            if self.closing:
                return
            if self.root.state() == 'iconic':
                self.hide_to_tray()
            self._watch_id = self.root.after(300, self._watch_state)
        except Exception:
            pass

    def log(self, text, err=False):
        def _do():
            try:
                if not self.log_text.winfo_exists():
                    return
                self.log_text.insert('end', str(text).rstrip('\r\n') + '\n', 'err' if err else ())
                self.log_text.see('end')
                lines = int(self.log_text.index('end-1c').split('.')[0])
                if lines > 1500:
                    self.log_text.delete('1.0', f'{lines - 1000}.0')
            except Exception:
                pass
        self.root.after(0, _do)

    def set_status(self, text, kind='info'):
        color = {'info': '#2563eb', 'ok': '#15803d', 'warn': '#b45309', 'err': '#b91c1c'}.get(kind, '#2563eb')
        def _do():
            try:
                self.status_var.set(text)
                self.status_lbl.configure(fg=color)
            except Exception:
                pass
        self.root.after(0, _do)

    def hide_to_tray(self):
        self.root.after(0, self.root.withdraw)
        if self.icon is not None:
            try:
                self.icon.visible = True
                self.icon.notify('已隐藏到托盘，右键托盘图标可显示主窗口或退出。', TITLE)
            except Exception:
                pass

    def show_window(self):
        def _do():
            try:
                self.root.deiconify()
                self.root.state('normal')
                bring_to_front(find_launcher_window())
            except Exception:
                pass
        self.root.after(0, _do)

    def open_browser(self):
        def _do():
            webbrowser.open(f'http://127.0.0.1:{self.port}')
        self.root.after(0, _do)

    def quit_app(self):
        if self.closing:
            return
        self.closing = True
        if self.proc is not None:
            kill_tree(self.proc)
        kill_project_workers()
        if self.icon is not None:
            try:
                self.icon.visible = False
            except Exception:
                pass
        try:
            self.root.after(0, self.root.quit)
        except Exception:
            pass
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass
        try:
            self.root.destroy()
        except Exception:
            pass
        # 托盘线程或 Tk 回调偶发阻塞时兜底，确保进程与托盘图标一起消失
        threading.Timer(1.0, lambda: os._exit(0)).start()

    def start_server(self):
        threading.Thread(target=self._start_server_worker, daemon=True).start()

    def _start_server_worker(self):
        self.log('=' * 56)
        self.log(TITLE)
        self.log('项目目录：' + str(ROOT))
        self.log('=' * 56)
        cleanup_runtime_dirs()
        if not (ROOT / 'app' / 'server.py').is_file():
            self.set_status('缺少 app\\server.py', 'err')
            self.log('[错误] 未找到 app\\server.py，请将本 exe 放在项目根目录后运行。', err=True)
            self.root.after(0, lambda: self.messagebox.showerror(TITLE, '未找到 app\\server.py，请将 exe 放在项目根目录。'))
            return

        if port_listening(self.port):
            self.started = True
            self.set_status('服务已在运行', 'ok')
            self.log(f'[提示] 服务已在 http://127.0.0.1:{self.port} 运行，无需重复启动。')
            if '--no-browser' not in sys.argv[1:]:
                self.open_browser()
            return

        py = find_python()
        if not py:
            self.set_status('缺少 Python 3.11', 'err')
            self.log('[错误] 未找到 Python 3.11 x64，请先安装 Python 3.11 并运行 install_offline.bat。', err=True)
            self.root.after(0, lambda: self.messagebox.showerror(TITLE, '未找到 Python 3.11，请先安装并运行 install_offline.bat。'))
            return

        env = os.environ.copy()
        env['PYTHONIOENCODING'] = 'utf-8'
        env['PYTHONUTF8'] = '1'
        env['LS_PORT'] = str(self.port)
        self.set_status('正在运行环境自检...', 'info')
        self.log('正在运行环境自检...')
        try:
            r = subprocess.run(py + ['app/check_env.py'], cwd=str(ROOT), env=env,
                               capture_output=True, text=True, encoding='utf-8', errors='replace',
                               timeout=180, creationflags=NO_WINDOW)
            self.log(r.stdout or '')
            if r.returncode != 0:
                self.log(r.stderr or '', err=True)
                self.set_status('环境自检未通过', 'err')
                self.root.after(0, lambda: self.messagebox.showerror(TITLE, '环境自检未通过，请查看窗口日志。'))
                return
        except Exception as e:
            self.set_status('环境自检失败', 'err')
            self.log(f'[错误] 环境自检异常：{e}', err=True)
            return

        args = ['app/server.py'] + [a for a in sys.argv[1:] if a == '--no-browser']
        self.set_status('正在启动服务...', 'info')
        self.log(f'正在启动服务，局域网访问：http://<本机IP>:{self.port}')
        try:
            proc = subprocess.Popen(py + args, cwd=str(ROOT), env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, encoding='utf-8', errors='replace', bufsize=1,
                                    creationflags=NO_WINDOW)
            self.proc = proc
            self.started = True
            self.set_status('服务运行中', 'ok')
            for line in proc.stdout:
                if self.closing:
                    break
                self.log(line.rstrip('\r\n'))
            code = proc.wait()
            if not self.closing:
                self.set_status(f'服务已停止（退出码 {code}）', 'err')
                self.log(f'[提示] 服务进程已退出，退出码 {code}', err=(code != 0))
        except Exception as e:
            if not self.closing:
                self.set_status('服务启动失败', 'err')
                self.log(f'[错误] 启动服务异常：{e}', err=True)

    def run(self):
        self.start_server()
        self.root.mainloop()


def _fatal(exc):
    import traceback
    msg = traceback.format_exc()
    try:
        (ROOT / 'logs').mkdir(exist_ok=True)
        (ROOT / 'logs' / 'launcher_error.log').write_text(msg, encoding='utf-8')
    except Exception:
        pass
    try:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk()
        r.withdraw()
        messagebox.showerror(TITLE, '启动器发生异常：\n' + str(exc)[:300] + '\n详见 logs\\launcher_error.log')
        r.destroy()
    except Exception:
        pass


def main():
    try:
        handle, already = acquire_single_instance()
        port = get_port()
        if already:
            found = notify_already_running()
            if not found and '--no-browser' not in sys.argv[1:]:
                webbrowser.open(f'http://127.0.0.1:{port}')
            return 0
        app = LauncherApp(port)
        app.run()
        return 0
    except Exception as e:
        _fatal(e)
        return 1


if __name__ == '__main__':
    sys.exit(main())

# coding=utf-8
"""全局路径定义：全部相对项目根目录，保证整目录可移植。"""
import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / 'app'
TEMPLATES_DIR = ROOT / 'templates'
STATIC_DIR = ROOT / 'static'
DATA_DIR = ROOT / 'data'
DB_PATH = DATA_DIR / 'localscribe.db'
LOG_DIR = ROOT / 'logs'
MODEL_DIR = ROOT / 'model'
FFMPEG_DIR = ROOT / 'ffmpeg'
LLAMA_DIR = ROOT / 'llama_bin'
QWEN_DIR = ROOT / 'qwen_asr_gguf'
WHEELS_DIR = ROOT / 'wheels'

for _d in (DATA_DIR, DATA_DIR / 'users', LOG_DIR, STATIC_DIR / 'img'):
    _d.mkdir(parents=True, exist_ok=True)


def _find_bin(name: str) -> str:
    """优先使用项目自带 ffmpeg，其次环境变量，最后系统 PATH。"""
    env = os.environ.get('QWEN_ASR_' + name.upper())
    candidates = [
        FFMPEG_DIR / 'bin' / (name + '.exe'),
        FFMPEG_DIR / (name + '.exe'),
    ]
    if env:
        candidates.insert(0, Path(env))
    for c in candidates:
        if c.is_file():
            return str(c)
    found = shutil.which(name)
    if found:
        return found
    return str(FFMPEG_DIR / 'bin' / (name + '.exe'))


FFMPEG = _find_bin('ffmpeg')
FFPROBE = _find_bin('ffprobe')
LLAMA_SERVER = LLAMA_DIR / 'llama-server.exe'
DEFAULT_LOCAL_GGUF = MODEL_DIR / 'Qwen3.5-4B-Q4_K_M.gguf'


def user_dir(user_id: int) -> Path:
    p = DATA_DIR / 'users' / str(int(user_id))
    p.mkdir(parents=True, exist_ok=True)
    return p


def task_dir(user_id: int, task_id: int) -> Path:
    p = user_dir(user_id) / str(int(task_id))
    for sub in ('source', 'output', 'versions', 'shots'):
        (p / sub).mkdir(parents=True, exist_ok=True)
    return p


def rel_data(path) -> str:
    """转为相对 DATA_DIR 的字符串，供数据库存储与 URL 使用。"""
    p = Path(path).resolve()
    try:
        return p.relative_to(DATA_DIR.resolve()).as_posix()
    except ValueError:
        return p.as_posix()


def abs_data(rel: str) -> Path:
    """从相对路径还原绝对路径，强制限制在 DATA_DIR 内。"""
    base = DATA_DIR.resolve()
    p = (base / str(rel or '')).resolve()
    if p != base and base not in p.parents:
        raise ValueError('非法文件路径')
    return p

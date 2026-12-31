# coding=utf-8
"""管理员一键备份：SQLite 在线备份（WAL 一致）+ data 目录打包为 zip。"""
import re
import shutil
import sqlite3
import threading
import zipfile
from datetime import datetime
from pathlib import Path

from paths import ROOT, DATA_DIR, DB_PATH
import logger

BACKUP_DIR = ROOT / 'backups'
BACKUP_NAME_RE = re.compile(r'^LocalScribe备份_\d{14}\.zip$')
KEEP_COUNT = 10
DB_FILES = {'localscribe.db', 'localscribe.db-wal', 'localscribe.db-shm'}
_lock = threading.Lock()


def backup_dir() -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    return BACKUP_DIR


def fmt_size(n: int) -> str:
    n = float(n or 0)
    if n < 1024:
        return f'{int(n)} B'
    if n < 1048576:
        return f'{n/1024:.1f} KB'
    if n < 1073741824:
        return f'{n/1048576:.1f} MB'
    return f'{n/1073741824:.2f} GB'


def list_backups():
    items = []
    for p in sorted(backup_dir().glob('LocalScribe备份_*.zip'), key=lambda x: x.name, reverse=True):
        if not BACKUP_NAME_RE.fullmatch(p.name):
            continue
        st = p.stat()
        stamp = p.name[len('LocalScribe备份_'):-4]
        try:
            created = datetime.strptime(stamp, '%Y%m%d%H%M%S').strftime('%Y-%m-%d %H:%M:%S')
        except ValueError:
            created = stamp
        items.append({'name': p.name, 'size': st.st_size, 'size_text': fmt_size(st.st_size),
                      'created_at': created})
    return items


def create_backup():
    """生成一份完整备份；返回备份信息与跳过的文件列表。"""
    with _lock:
        stamp = datetime.now().strftime('%Y%m%d%H%M%S')
        name = f'LocalScribe备份_{stamp}.zip'
        dest = backup_dir() / name
        tmp = backup_dir() / ('_tmp_' + stamp)
        tmp.mkdir(parents=True, exist_ok=True)
        skipped = []
        try:
            # 1) SQLite 在线备份，保证 WAL 模式下事务一致性
            src = sqlite3.connect(str(DB_PATH), timeout=30)
            try:
                dst = sqlite3.connect(str(tmp / 'localscribe.db'))
                try:
                    src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()

            # 2) 复制 data/ 下其余文件（上传源视频、音频、转录稿、整理稿、截图）
            for item in DATA_DIR.iterdir():
                if item.name in DB_FILES:
                    continue
                target = tmp / item.name
                try:
                    if item.is_dir():
                        shutil.copytree(item, target, dirs_exist_ok=True)
                    elif item.is_file():
                        shutil.copy2(item, target)
                except Exception as e:
                    skipped.append(item.name)
                    logger.warning(f'backup skip {item.name}: {e}')

            # 3) 打包：zip 根目录直接是 localscribe.db 与 users/，解压到 data/ 即可恢复
            with zipfile.ZipFile(dest, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as z:
                for item in tmp.rglob('*'):
                    if item.is_file():
                        z.write(item, item.relative_to(tmp).as_posix())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

        # 4) 仅保留最近 KEEP_COUNT 份
        for old in list_backups()[KEEP_COUNT:]:
            (backup_dir() / old['name']).unlink(missing_ok=True)

        st = dest.stat()
        return {'name': name, 'size': st.st_size, 'size_text': fmt_size(st.st_size),
                'created_at': datetime.strptime(stamp, '%Y%m%d%H%M%S').strftime('%Y-%m-%d %H:%M:%S'),
                'skipped': skipped}


def get_backup_path(name):
    if not BACKUP_NAME_RE.fullmatch(str(name or '')):
        return None
    p = backup_dir() / name
    return p if p.is_file() else None


def delete_backup(name) -> bool:
    p = get_backup_path(name)
    if not p:
        return False
    p.unlink(missing_ok=True)
    return True

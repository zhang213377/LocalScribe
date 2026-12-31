# coding=utf-8
"""详细日志：运行日志按天轮转 + 任务阶段日志入库。"""
import logging
from datetime import datetime, timedelta
from pathlib import Path

import db
from paths import LOG_DIR


class DailyFileHandler(logging.FileHandler):
    """跨天自动切换当天日志文件，并顺带清理过期日志。"""
    def __init__(self, log_dir: Path):
        self.log_dir = Path(log_dir)
        self.day = datetime.now().strftime('%Y-%m-%d')
        super().__init__(str(self.log_dir / (self.day + '.log')), encoding='utf-8')

    def emit(self, record):
        day = datetime.now().strftime('%Y-%m-%d')
        if day != self.day:
            self.acquire()
            try:
                self.close()
                self.day = day
                self.baseFilename = str(self.log_dir / (day + '.log'))
                self.mode = 'a'
                self.stream = self._open()
                try:
                    rotate_logs()
                except Exception:
                    pass
            finally:
                self.release()
        super().emit(record)


def get_logger() -> logging.Logger:
    log = logging.getLogger('localscribe')
    if log.handlers:
        return log
    log.setLevel(logging.INFO)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fh = DailyFileHandler(LOG_DIR)
    fh.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s'))
    log.addHandler(fh)
    return log


def info(msg: str):
    get_logger().info(msg)


def error(msg: str):
    get_logger().error(msg, exc_info=True)


def log_stage(task_id: int, stage: str, result='ok', message='', wait_sec=0.0, duration_sec=0.0):
    t = db.q1('SELECT * FROM tasks WHERE id=?', (task_id,))
    if not t:
        return
    u = db.q1('SELECT username FROM users WHERE id=?', (t['owner_id'],))
    db.ex('''INSERT INTO task_logs(task_id,user_id,username,task_name,scheme_name,stage,
             submit_at,queue_at,wait_sec,start_at,end_at,duration_sec,result,message)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
          (task_id, t['owner_id'], u['username'] if u else '', t['name'], t['scheme_name'] or '',
           stage, t['submit_at'], t['queue_at'], round(float(wait_sec or 0), 1),
           t['start_at'] or db.now(), db.now(), round(float(duration_sec or 0), 1), result, message or ''))
    info(f"stage task={task_id} stage={stage} result={result} wait={wait_sec:.1f}s dur={duration_sec:.1f}s {message}")


def rotate_logs():
    row = db.q1('SELECT value FROM sys_settings WHERE key=?', ('log_keep_days',))
    days = int((row or {}).get('value') or 30)
    cutoff = datetime.now() - timedelta(days=days)
    for p in LOG_DIR.glob('*.log'):
        try:
            stamp = datetime.strptime(p.stem, '%Y-%m-%d')
            if stamp < cutoff:
                p.unlink(missing_ok=True)
        except ValueError:
            pass
    db.ex('DELETE FROM login_logs WHERE created_at < ?', (cutoff.strftime('%Y-%m-%d %H:%M:%S'),))
    db.ex('DELETE FROM audit_logs WHERE created_at < ?', (cutoff.strftime('%Y-%m-%d %H:%M:%S'),))

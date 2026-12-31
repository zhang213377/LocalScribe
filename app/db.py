# coding=utf-8
"""SQLite 3 数据库层：WAL、外键、FTS5 trigram 中文全文检索。"""
import json
import sqlite3
import threading
from datetime import datetime
from contextlib import contextmanager
from pathlib import Path

from paths import DB_PATH

_local = threading.local()
_init_lock = threading.Lock()


def now() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def get_conn() -> sqlite3.Connection:
    conn = getattr(_local, 'conn', None)
    if conn is None:
        conn = sqlite3.connect(str(DB_PATH), timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('PRAGMA busy_timeout=30000')
        _local.conn = conn
    return conn


@contextmanager
def tx():
    conn = get_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def q(sql: str, args=()):
    return [dict(r) for r in get_conn().execute(sql, args).fetchall()]


def q1(sql: str, args=()):
    r = get_conn().execute(sql, args).fetchone()
    return dict(r) if r else None


def ex(sql: str, args=()):
    with tx() as conn:
        cur = conn.execute(sql, args)
        return cur.lastrowid


def jdump(obj) -> str:
    return json.dumps(obj if obj is not None else {}, ensure_ascii=False)


def jload(s, default=None):
    try:
        return json.loads(s) if s else (default if default is not None else {})
    except Exception:
        return default if default is not None else {}


SCHEMA = r"""
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL UNIQUE,
  display_name TEXT NOT NULL DEFAULT '',
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'user',
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  last_login_at TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  client_ip TEXT DEFAULT '',
  user_agent TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE TABLE IF NOT EXISTS login_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER, username TEXT DEFAULT '', ip TEXT DEFAULT '',
  result TEXT NOT NULL, message TEXT DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sys_settings (
  key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '',
  updated_by INTEGER, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS dict_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  group_key TEXT NOT NULL,
  code TEXT NOT NULL, label TEXT NOT NULL, value TEXT NOT NULL DEFAULT '',
  extra_json TEXT DEFAULT '{}',
  sort_no INTEGER NOT NULL DEFAULT 0,
  enabled INTEGER NOT NULL DEFAULT 1,
  remark TEXT DEFAULT '',
  UNIQUE(group_key, code)
);
CREATE TABLE IF NOT EXISTS prompts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL DEFAULT 'refine',
  name TEXT NOT NULL, description TEXT DEFAULT '',
  system_prompt TEXT NOT NULL DEFAULT '', user_template TEXT NOT NULL DEFAULT '{text}',
  sort_no INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS schemes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sort_no INTEGER NOT NULL DEFAULT 0,
  name TEXT NOT NULL,
  scene TEXT NOT NULL DEFAULT '会议整理',
  extract_cfg_json TEXT NOT NULL DEFAULT '{}',
  asr_cfg_json TEXT NOT NULL DEFAULT '{}',
  refine_cfg_json TEXT NOT NULL DEFAULT '{}',
  enabled INTEGER NOT NULL DEFAULT 0,
  limit_type TEXT NOT NULL DEFAULT 'self',
  allowed_user_ids TEXT NOT NULL DEFAULT '[]',
  created_by INTEGER,
  created_at TEXT NOT NULL, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS glossaries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  scope_type TEXT NOT NULL DEFAULT 'self',
  created_by INTEGER NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS glossary_terms (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  glossary_id INTEGER NOT NULL REFERENCES glossaries(id) ON DELETE CASCADE,
  source_word TEXT NOT NULL, target_word TEXT NOT NULL,
  sort_no INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS glossary_scope (
  glossary_id INTEGER NOT NULL REFERENCES glossaries(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  PRIMARY KEY (glossary_id, user_id)
);
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  scene TEXT NOT NULL DEFAULT '会议整理',
  scheme_id INTEGER,
  scheme_name TEXT DEFAULT '',
  scheme_snapshot_json TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'queued',
  current_stage TEXT DEFAULT 'extract',
  glossary_id INTEGER,
  remark TEXT DEFAULT '',
  custom_cfg_json TEXT NOT NULL DEFAULT '{}',
  merged INTEGER NOT NULL DEFAULT 0,
  source_count INTEGER NOT NULL DEFAULT 0,
  submit_at TEXT NOT NULL, queue_at TEXT NOT NULL,
  start_at TEXT, finish_at TEXT, updated_at TEXT,
  error_msg TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_tasks_owner ON tasks(owner_id, submit_at DESC);
CREATE TABLE IF NOT EXISTS task_files (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  sub_index INTEGER NOT NULL DEFAULT 0,
  original_name TEXT NOT NULL,
  source_rel TEXT NOT NULL DEFAULT '',
  audio_rel TEXT NOT NULL DEFAULT '',
  duration_sec REAL DEFAULT 0,
  status TEXT DEFAULT 'pending',
  error_msg TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS task_stages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  stage TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
  started_at TEXT, finished_at TEXT,
  wait_sec REAL DEFAULT 0, elapsed_sec REAL DEFAULT 0,
  message TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS task_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
  username TEXT DEFAULT '', task_name TEXT DEFAULT '', scheme_name TEXT DEFAULT '',
  stage TEXT NOT NULL, submit_at TEXT, queue_at TEXT,
  wait_sec REAL DEFAULT 0, start_at TEXT, end_at TEXT,
  duration_sec REAL DEFAULT 0, result TEXT DEFAULT 'ok', message TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_tasklogs_stage ON task_logs(stage, queue_at DESC);
CREATE TABLE IF NOT EXISTS task_versions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  kind TEXT NOT NULL DEFAULT 'refined',
  parent_id INTEGER,
  sub_index INTEGER NOT NULL DEFAULT 0,
  title TEXT NOT NULL,
  file_rel TEXT NOT NULL DEFAULT '',
  content_text TEXT NOT NULL DEFAULT '',
  source_prompt TEXT DEFAULT '',
  backend TEXT DEFAULT '',
  created_by INTEGER,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  sort_no INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_versions_task ON task_versions(task_id, kind, sort_no);
CREATE TABLE IF NOT EXISTS align_tokens (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  file_sub_index INTEGER NOT NULL DEFAULT 0,
  seq_no INTEGER NOT NULL DEFAULT 0,
  text TEXT NOT NULL, start_sec REAL NOT NULL, end_sec REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_align_task ON align_tokens(task_id, file_sub_index, seq_no);
CREATE TABLE IF NOT EXISTS audit_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER, username TEXT DEFAULT '',
  action TEXT NOT NULL, target TEXT DEFAULT '',
  detail_json TEXT DEFAULT '{}', ip TEXT DEFAULT '', created_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS fts_contents USING fts5(
  task_id UNINDEXED, version_id UNINDEXED, owner_id UNINDEXED,
  title, content, tokenize='trigram'
);
"""


def sync_fts_version(version_id: int):
    v = q1('SELECT * FROM task_versions WHERE id=?', (version_id,))
    t = q1('SELECT owner_id FROM tasks WHERE id=?', (v['task_id'],)) if v else None
    if not v or not t:
        return
    with tx() as conn:
        conn.execute('DELETE FROM fts_contents WHERE version_id=?', (version_id,))
        if v['content_text'] or v['title']:
            conn.execute(
                'INSERT INTO fts_contents(task_id,version_id,owner_id,title,content) VALUES(?,?,?,?,?)',
                (v['task_id'], version_id, t['owner_id'], v['title'], v['content_text'] or ''))


def _migrate():
    """老库平滑补列，避免运行期报 no such column。"""
    tcols = {r['name'] for r in q('PRAGMA table_info(tasks)')}
    if 'updated_at' not in tcols:
        ex('ALTER TABLE tasks ADD COLUMN updated_at TEXT')
    scols = {r['name'] for r in q('PRAGMA table_info(schemes)')}
    if 'created_by' not in scols:
        ex('ALTER TABLE schemes ADD COLUMN created_by INTEGER')
        admin = q1("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1")
        if admin:
            ex('UPDATE schemes SET created_by=? WHERE created_by IS NULL', (admin['id'],))
    # 兼容历史方案中 created_by 为空的情况，回填最早管理员
    if q1('SELECT 1 FROM schemes WHERE created_by IS NULL LIMIT 1'):
        admin = q1("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1")
        if admin:
            ex('UPDATE schemes SET created_by=? WHERE created_by IS NULL', (admin['id'],))


def init_db():
    with _init_lock:
        conn = get_conn()
        conn.executescript(SCHEMA)
        conn.commit()
        # 初始管理员 admin / 普通用户 demo
        from auth import hash_password
        if not q1('SELECT id FROM users WHERE username=?', ('admin',)):
            ex('INSERT INTO users(username,display_name,password_hash,role,enabled,created_at) VALUES(?,?,?,?,?,?)',
               ('admin', '系统管理员', hash_password('admin123'), 'admin', 1, now()))
        defaults = {
            'site_title': '听记（LocalScribe）- 音视频转录整理系统',
            'app_name': '听记-音视频转录整理系统',
            'slogan': '单机（内网）可用、操作便捷简单、使用场景广泛、数据安全可控',
            'footer': '垫江公安三脚猫数创工作室 · 听记 LocalScribe',
            'server_port': '18768',
            'model_coexist_mode': 'exclusive',
            'idle_unload_minutes': '10',
            'log_keep_days': '30',
            'max_upload_mb': '2048',
            'local_gguf': 'model\\Qwen3.5-4B-Q4_K_M.gguf',
            'default_backend': 'local',
            'api_base_url': '', 'api_key': '', 'api_model': '',
            'api_access': 'off', 'api_allowed_users': '',
            'repo_url': 'https://github.com/zhang213377/LocalScribe',
        }
        for k, v in defaults.items():
            if not q1('SELECT key FROM sys_settings WHERE key=?', (k,)):
                ex('INSERT INTO sys_settings(key,value) VALUES(?,?)', (k, v))
        # 默认参数项
        seed_dicts = [
            ('audio_extract', 'ch0', '只取第 0 声道（录播反相音轨必选）', '0-0', 1, 'channelmap=0-0'),
            ('audio_extract', 'ch1', '只取第 1 声道', '1-0', 2, 'channelmap=1-0'),
            ('audio_extract', 'mix', '左右声道混合（普通音源）', 'mix', 3, '-ac 1'),
            ('asr_precision', 'int4', 'int4（快速，推荐）', 'int4', 1, ''),
            ('asr_precision', 'int8', 'int8（精度略高）', 'int8', 2, ''),
            ('asr_language', 'auto', '自动检测', 'auto', 1, ''),
            ('asr_language', 'zh', '中文', 'zh', 2, ''),
            ('asr_language', 'en', '英文', 'en', 3, ''),
            ('asr_language', 'yue', '粤语', 'yue', 4, ''),
            ('local_model', 'ctx32768', '32768', '32768', 1, ''),
            ('local_model', 'ctx64000', '64000', '64000', 2, ''),
        ]
        for gk, code, label, val, sort, remark in seed_dicts:
            if not q1('SELECT id FROM dict_items WHERE group_key=? AND code=?', (gk, code)):
                ex('INSERT INTO dict_items(group_key,code,label,value,sort_no,remark) VALUES(?,?,?,?,?,?)',
                   (gk, code, label, val, sort, remark))
        seed_prompts = [
            ('refine', '内容整理', '转录稿校对、去口语、重断句',
             '你是中文 transcription 校对专家，请在不改变原意的前提下修正错别字、去除无意义语气词、补全标点并合理分段。',
             '请整理以下转录内容：\n\n{text}', 1),
            ('refine', '会议纪要', '提炼议题、结论与待办',
             '你是会议纪要秘书，请依据转录内容输出：会议主题、主要议题、形成结论、待办事项（含责任人/时限，若无则写未明确）。',
             '请根据以下会议转录生成会议纪要：\n\n{text}', 2),
            ('re_refine', '精简摘要', '压缩为要点摘要',
             '请将文本压缩为简明要点，保留关键事实与数字。',
             '请提炼以下内容要点：\n\n{text}', 1),
            ('re_refine', '改写成正式文稿', '口语转书面语',
             '请将口语化文本改写为规范书面语，不增删事实。',
             '请将以下文字改写为正式文稿：\n\n{text}', 2),
        ]
        for kind, name, desc, sysp, usert, sort in seed_prompts:
            if not q1('SELECT id FROM prompts WHERE kind=? AND name=?', (kind, name)):
                ex('INSERT INTO prompts(kind,name,description,system_prompt,user_template,sort_no) VALUES(?,?,?,?,?,?)',
                   (kind, name, desc, sysp, usert, sort))
        _migrate()

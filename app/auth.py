# coding=utf-8
"""认证与会话：scrypt 加盐哈希、Cookie 会话、在线统计、登录限流。"""
import os
import hmac
import hashlib
import secrets
import threading
from datetime import datetime, timedelta
from functools import wraps

from flask import request, jsonify, redirect, has_request_context

import db

TOKEN_COOKIE = 'ls_token'
IDLE_MINUTES = 30
SESSION_HOURS = 12
_fail_lock = threading.Lock()
_failures = {}  # key -> [count, lock_until_ts]


def hash_password(pwd: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(str(pwd).encode('utf-8'), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return 'scrypt$' + salt.hex() + '$' + dk.hex()


def verify_password(pwd: str, stored: str) -> bool:
    try:
        alg, salt_hex, dk_hex = stored.split('$', 2)
        if alg != 'scrypt':
            return False
        dk = hashlib.scrypt(str(pwd).encode('utf-8'), salt=bytes.fromhex(salt_hex),
                            n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


def _fmt(dt: datetime) -> str:
    return dt.strftime('%Y-%m-%d %H:%M:%S')


def login_check_limit(key: str):
    import time
    with _fail_lock:
        cnt, until = _failures.get(key, (0, 0))
        if until > time.time():
            return int(until - time.time())
        return 0


def login_fail(key: str):
    import time
    with _fail_lock:
        cnt, until = _failures.get(key, (0, 0))
        if until and until <= time.time():
            cnt, until = 0, 0
        cnt += 1
        if cnt >= 5:
            until = time.time() + 60
            cnt = 0
        _failures[key] = (cnt, until)
        return int(max(0, until - time.time()))


def login_clear(key: str):
    with _fail_lock:
        _failures.pop(key, None)


def create_session(user_id: int, ip: str = '', ua: str = '') -> str:
    token = secrets.token_hex(24)
    now = datetime.now()
    db.ex('INSERT INTO sessions(token,user_id,created_at,last_seen_at,expires_at,client_ip,user_agent) VALUES(?,?,?,?,?,?,?)',
          (token, user_id, _fmt(now), _fmt(now), _fmt(now + timedelta(hours=SESSION_HOURS)), ip, ua[:200]))
    return token


def destroy_session(token: str):
    if token:
        db.ex('DELETE FROM sessions WHERE token=?', (token,))


def destroy_user_sessions(user_id: int, keep_token: str = None):
    """密码变更时失效其他会话；keep_token 用于保留当前会话。"""
    if keep_token:
        db.ex('DELETE FROM sessions WHERE user_id=? AND token<>?', (user_id, keep_token))
    else:
        db.ex('DELETE FROM sessions WHERE user_id=?', (user_id,))


def get_current_user():
    token = request.cookies.get(TOKEN_COOKIE) or request.headers.get('X-LS-Token', '')
    if not token:
        return None
    s = db.q1('SELECT * FROM sessions WHERE token=?', (token,))
    if not s:
        return None
    now = datetime.now()
    if datetime.strptime(s['expires_at'], '%Y-%m-%d %H:%M:%S') < now:
        destroy_session(token)
        return None
    if datetime.strptime(s['last_seen_at'], '%Y-%m-%d %H:%M:%S') < now - timedelta(minutes=IDLE_MINUTES):
        destroy_session(token)
        return None
    # 最多每 30 秒写一次心跳，避免高频写库
    if (now - datetime.strptime(s['last_seen_at'], '%Y-%m-%d %H:%M:%S')).total_seconds() >= 30:
        db.ex('UPDATE sessions SET last_seen_at=? WHERE token=?', (_fmt(now), token))
    u = db.q1('SELECT id,username,display_name,role,enabled FROM users WHERE id=?', (s['user_id'],))
    if not u or not u['enabled']:
        return None
    u['token'] = token
    return u


def online_count() -> int:
    cutoff = _fmt(datetime.now() - timedelta(seconds=90))
    now = _fmt(datetime.now())
    row = db.q1('''SELECT COUNT(DISTINCT s.user_id) AS n FROM sessions s
                   JOIN users u ON u.id=s.user_id AND u.enabled=1
                   WHERE s.last_seen_at>=? AND s.expires_at>?''',
                (cutoff, now))
    return int(row['n']) if row else 0


def require_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        u = get_current_user()
        if not u:
            if request.path.startswith('/api/'):
                return jsonify(ok=False, error='未登录或会话已过期'), 401
            return redirect('/login')
        request.current_user = u
        return fn(*args, **kwargs)
    return wrapper


def require_admin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        u = getattr(request, 'current_user', None) or get_current_user()
        if not u:
            if request.path.startswith('/api/'):
                return jsonify(ok=False, error='未登录'), 401
            return redirect('/login')
        if u['role'] != 'admin':
            if request.path.startswith('/api/'):
                return jsonify(ok=False, error='需要管理员权限'), 403
            return '无权限访问', 403
        request.current_user = u
        return fn(*args, **kwargs)
    return wrapper


def audit(action, target='', detail=None, user=None):
    in_ctx = has_request_context()
    u = user or (getattr(request, 'current_user', None) if in_ctx else None)
    ip = (request.remote_addr or '') if in_ctx else ''
    db.ex('INSERT INTO audit_logs(user_id,username,action,target,detail_json,ip,created_at) VALUES(?,?,?,?,?,?,?)',
          (u['id'] if u else None, u['username'] if u else '',
           action, str(target), db.jdump(detail or {}), ip, db.now()))

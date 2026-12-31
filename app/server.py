# coding=utf-8
"""听记（LocalScribe）Web 服务入口。"""
import os
import sys
import re
import io
import json
import time
import uuid
import mimetypes
import threading
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

APP_DIR = Path(__file__).resolve().parent
ROOT = APP_DIR.parent
sys.path.insert(0, str(APP_DIR))

from flask import (Flask, render_template, request, jsonify, redirect, url_for,
                   make_response, send_file)
from waitress import serve

import db
import auth
import logger
import system_monitor as monitor
import api_client
from api_access import api_allowed
import task_service as ts
import content_service as cs
import backup_service as bkp
import file_manager as fm
from paths import FFPROBE, DATA_DIR, LOG_DIR, abs_data, rel_data, user_dir, task_dir
from scheduler import controller

app = Flask(__name__, template_folder=str(ROOT / 'templates'), static_folder=str(ROOT / 'static'))
app.config['TEMPLATES_AUTO_RELOAD'] = True
app.config['MAX_CONTENT_LENGTH'] = 4 * 1024 * 1024 * 1024

ALLOWED_EXT = {'.mp4', '.mov', '.mkv', '.avi', '.flv', '.webm', '.m4v', '.ts',
               '.mp3', '.wav', '.m4a', '.aac', '.flac', '.ogg', '.opus', '.wma'}
ADMIN_PAGES = {'schemes', 'params', 'settings', 'users', 'files'}
PAGES = {
    'dashboard': ('数据仪表', 'pages/dashboard.html'),
    'tasks': ('转录整理', 'pages/tasks.html'),
    'content': ('内容管理', 'pages/content.html'),
    'schemes': ('方案管理', 'pages/schemes.html'),
    'params': ('参数配置', 'pages/params.html'),
    'glossaries': ('词表设置', 'pages/glossaries.html'),
    'settings': ('系统设置', 'pages/settings.html'),
    'users': ('用户管理', 'pages/users.html'),
    'files': ('文件管理', 'pages/files.html'),
    'password': ('密码修改', 'pages/password.html'),
}


def ok(**kw):
    return jsonify(ok=True, **kw)


def fail(msg, code=400):
    return jsonify(ok=False, error=str(msg)), code


def site_cfg():
    return monitor.settings_map()


@app.errorhandler(404)
def _err_404(e):
    return fail('资源不存在', 404) if request.path.startswith('/api/') else ('页面不存在', 404)


@app.errorhandler(405)
def _err_405(e):
    return fail('请求方法不允许', 405) if request.path.startswith('/api/') else ('请求方法不允许', 405)


@app.errorhandler(413)
def _err_413(e):
    return fail('上传文件超过系统上限', 413)


@app.errorhandler(Exception)
def _err_500(e):
    logger.error(f'unhandled {request.method} {request.path}: {e}')
    return fail('服务器内部错误：' + str(e)[:200], 500)


LOCAL_HOSTS = {'localhost', '127.0.0.1', '::1'}


def _origin_allowed(origin: str) -> bool:
    """判断 Origin 是否与当前请求同源（兼容本地回环别名与反向代理）。"""
    try:
        o = urlparse(origin)
        h = urlparse(request.host_url)
    except Exception:
        return False
    if not o.hostname or not h.hostname:
        return False
    oh, hh = o.hostname.lower(), h.hostname.lower()
    if oh == hh:
        return True
    # localhost / 127.0.0.1 / ::1 属同一台本机，浏览器地址栏混用不应被拦截
    if oh in LOCAL_HOSTS and hh in LOCAL_HOSTS:
        return True
    # 反向代理场景：代理透传的 Host 与页面 Origin 一致
    xf = request.headers.get('X-Forwarded-Host', '')
    if xf and o.netloc.lower() == xf.split(',')[0].strip().lower():
        return True
    return False


@app.before_request
def _check_origin():
    """写操作同源校验，缓解 CSRF（无 Origin 头的命令行/脚本调用不受影响）。"""
    if request.method in ('POST', 'PUT', 'DELETE', 'PATCH'):
        origin = request.headers.get('Origin')
        if not origin:
            return
        # 现代浏览器由内核保证 Sec-Fetch-Site，经反向代理时仍可靠
        if request.headers.get('Sec-Fetch-Site') in ('same-origin', 'none'):
            return
        if not _origin_allowed(origin):
            return fail('跨站请求被拒绝', 403)


@app.after_request
def _static_no_cache(resp):
    """静态资源只做协商缓存，避免客户端持有旧版 JS/CSS 导致功能异常。"""
    if request.path.startswith('/static/'):
        resp.headers['Cache-Control'] = 'no-cache, must-revalidate'
    return resp


@app.context_processor
def inject_site():
    return {'site': site_cfg(), 'api_allowed': api_allowed(getattr(request, 'current_user', None))}


@app.route('/')
def index():
    return render_template('index.html', site=site_cfg())


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'GET':
        if auth.get_current_user():
            return redirect('/workbench')
        return render_template('login.html', site=site_cfg())
    data = request.get_json(force=True) or {}
    username = (data.get('username') or '').strip()
    pwd = str(data.get('password') or '')
    ip = request.remote_addr or ''
    key = username + '|' + ip
    left = auth.login_check_limit(key)
    if left:
        return fail(f'密码错误次数过多，请 {left} 秒后再试', 429)
    u = db.q1('SELECT * FROM users WHERE username=?', (username,))
    if not u or not u['enabled'] or not auth.verify_password(pwd, u['password_hash']):
        auth.login_fail(key)
        db.ex('INSERT INTO login_logs(user_id,username,ip,result,message,created_at) VALUES(?,?,?,?,?,?)',
              (u['id'] if u else None, username, ip, '失败', '账号或密码错误', db.now()))
        return fail('账号或密码错误', 401)
    auth.login_clear(key)
    token = auth.create_session(u['id'], ip, request.headers.get('User-Agent', ''))
    db.ex('UPDATE users SET last_login_at=? WHERE id=?', (db.now(), u['id']))
    db.ex('INSERT INTO login_logs(user_id,username,ip,result,message,created_at) VALUES(?,?,?,?,?,?)',
          (u['id'], username, ip, '成功', '登录成功', db.now()))
    resp = make_response(ok(token=token, role=u['role'], username=u['username']))
    resp.set_cookie(auth.TOKEN_COOKIE, token, httponly=True, samesite='Lax', max_age=auth.SESSION_HOURS * 3600)
    return resp


@app.route('/logout', methods=['POST', 'GET'])
@auth.require_auth
def logout():
    auth.audit('logout')
    auth.destroy_session(request.current_user['token'])
    resp = make_response(redirect('/') if request.method == 'GET' else ok())
    resp.delete_cookie(auth.TOKEN_COOKIE)
    return resp


@app.route('/workbench')
@auth.require_auth
def workbench():
    return render_template('workbench.html', site=site_cfg(), user=request.current_user, pages=PAGES)


@app.route('/page/<key>')
@auth.require_auth
def page(key):
    if key not in PAGES:
        return '页面不存在', 404
    if key in ADMIN_PAGES and request.current_user['role'] != 'admin':
        return '无权限访问', 403
    title, tpl = PAGES[key]
    return render_template(tpl, site=site_cfg(), user=request.current_user, title=title)


@app.route('/api/me')
@auth.require_auth
def api_me():
    s = site_cfg()
    s['api_key_set'] = bool(s.get('api_key'))
    s['api_key'] = ''
    s['api_allowed'] = api_allowed(request.current_user, s)
    return ok(user=request.current_user, site=s)


@app.route('/api/header')
@auth.require_auth
def api_header():
    q = controller.queue_counts()
    return ok(online=auth.online_count(), queues=q)


@app.route('/api/change_password', methods=['POST'])
@auth.require_auth
def api_change_password():
    d = request.get_json(force=True) or {}
    u = db.q1('SELECT * FROM users WHERE id=?', (request.current_user['id'],))
    if not auth.verify_password(str(d.get('old_password') or ''), u['password_hash']):
        return fail('原密码不正确')
    new = str(d.get('new_password') or '')
    if len(new) < 6:
        return fail('新密码至少 6 位')
    db.ex('UPDATE users SET password_hash=? WHERE id=?', (auth.hash_password(new), u['id']))
    auth.destroy_user_sessions(u['id'], keep_token=request.current_user['token'])
    auth.audit('change_password', u['id'])
    return ok(message='密码已修改，其他设备需重新登录')


@app.route('/api/settings', methods=['GET', 'POST'])
@auth.require_admin
def api_settings():
    if request.method == 'GET':
        s = site_cfg()
        s['api_key_set'] = bool(s.get('api_key'))
        s['api_key'] = ''  # 不回显密钥
        return ok(settings=s)
    d = request.get_json(force=True) or {}
    if 'repo_url' in d:
        ru = str(d['repo_url']).strip()
        if ru and not (ru.startswith('https://') or ru.startswith('http://')):
            return fail('开源链接须以 https:// 或 http:// 开头，或留空隐藏')
        d['repo_url'] = ru
    for k, v in d.items():
        if k == 'api_key' and not v:
            continue
        if k in ('site_title', 'app_name', 'slogan', 'footer', 'server_port', 'model_coexist_mode',
                 'idle_unload_minutes', 'log_keep_days', 'max_upload_mb', 'local_gguf',
                 'default_backend', 'api_base_url', 'api_key', 'api_model',
                 'api_access', 'api_allowed_users', 'repo_url'):
            db.ex('INSERT INTO sys_settings(key,value,updated_by,updated_at) VALUES(?,?,?,?) '
                  'ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_by=excluded.updated_by,updated_at=excluded.updated_at',
                  (k, str(v), request.current_user['id'], db.now()))
    safe_d = {k: ('***' if k == 'api_key' and v else v) for k, v in d.items()}
    auth.audit('update_settings', '', safe_d)
    return ok(message='设置已保存')


@app.route('/api/admin/api_test', methods=['POST'])
@auth.require_admin
def api_admin_api_test():
    d = request.get_json(force=True) or {}
    s = site_cfg()
    api_cfg = {
        'base_url': d.get('api_base_url') if d.get('api_base_url') is not None else s.get('api_base_url', ''),
        'api_key': d.get('api_key') or s.get('api_key', ''),
        'model': d.get('api_model') if d.get('api_model') is not None else s.get('api_model', ''),
        'temperature': 0.1,
    }
    try:
        t0 = time.time()
        reply = api_client.call_api([{'role': 'user', 'content': '请只回复：连接正常'}], api_cfg, timeout=25)
        return ok(message='调试成功', reply=(reply or '').strip()[:200],
                  elapsed_ms=int((time.time() - t0) * 1000), model=api_cfg.get('model') or '')
    except Exception as e:
        return fail('调试失败：' + str(e)[:300])


# ---------- 文件上传 ----------
@app.route('/api/upload', methods=['POST'])
@auth.require_auth
def api_upload():
    f = request.files.get('file')
    if not f or not f.filename:
        return fail('未选择文件')
    ext = Path(f.filename).suffix.lower()
    if ext not in ALLOWED_EXT:
        return fail('不支持的文件格式：' + ext)
    max_mb = int(site_cfg().get('max_upload_mb') or 2048)
    limit_bytes = max_mb * 1024 * 1024
    udir = user_dir(request.current_user['id']) / '_upload'
    udir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', Path(f.filename).name).strip(' .')
    dest = udir / (uuid.uuid4().hex[:12] + '_' + safe)
    # 边读边判上限，避免超大文件先落盘占满磁盘
    total = 0
    try:
        with dest.open('wb') as out:
            while True:
                chunk = f.stream.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit_bytes:
                    raise ValueError(f'文件超过上限 {max_mb} MB')
                out.write(chunk)
    except Exception as e:
        dest.unlink(missing_ok=True)
        return fail(str(e))
    dur = 0.0
    try:
        out = subprocess.check_output(
            [FFPROBE, '-v', 'error', '-show_entries', 'format=duration',
             '-of', 'default=noprint_wrappers=1:nokey=1', str(dest)],
            stderr=subprocess.DEVNULL, timeout=30)
        dur = float(out.decode('utf-8', 'replace').strip())
    except Exception:
        pass
    return ok(original_name=safe, source_rel=rel_data(dest),
              size=total, duration_sec=round(dur, 2))


def _check_file_access(user, rel: str):
    """白名单：仅允许 users/<uid>/... 下的文件，禁止访问数据库、日志等根目录文件。"""
    try:
        p = abs_data(rel)
        parts = p.relative_to(DATA_DIR.resolve()).parts
    except Exception:
        return None
    # 至少 users/<uid>/_upload/<file> 或 users/<uid>/<task_id>/<category>/<file>
    if len(parts) < 4 or parts[0] != 'users':
        return None
    try:
        uid = int(parts[1])
    except ValueError:
        return None
    if user['role'] != 'admin' and uid != user['id']:
        return None
    sub = parts[2]
    if sub == '_upload':
        return p if uid == user['id'] or user['role'] == 'admin' else None
    if sub.isdigit():
        t = db.q1('SELECT owner_id FROM tasks WHERE id=?', (int(sub),))
        if not t:
            return None
        if user['role'] != 'admin' and (t['owner_id'] != user['id'] or t['owner_id'] != uid):
            return None
        return p
    return None


@app.route('/api/view/<path:rel>')
@auth.require_auth
def api_view(rel):
    p = _check_file_access(request.current_user, rel)
    if not p or not p.is_file():
        return fail('文件不存在或无权限', 404)
    mt = mimetypes.guess_type(p.name)[0] or 'application/octet-stream'
    return send_file(str(p), mimetype=mt, conditional=True)


@app.route('/api/download/<path:rel>')
@auth.require_auth
def api_download(rel):
    p = _check_file_access(request.current_user, rel)
    if not p or not p.is_file():
        return fail('文件不存在或无权限', 404)
    return send_file(str(p), as_attachment=True, download_name=p.name)


# ---------- 任务 ----------
@app.route('/api/tasks', methods=['GET', 'POST'])
@auth.require_auth
def api_tasks():
    if request.method == 'GET':
        return ok(tasks=ts.list_tasks(request.current_user, request.args),
                  total=ts.count_tasks(request.current_user, request.args))
    d = request.get_json(force=True) or {}
    uploads = d.get('uploads') or []
    if not uploads:
        return fail('请先上传音视频文件')
    try:
        tid = ts.create_task(request.current_user, d, uploads)
        return ok(task_id=tid, message='任务已提交，正在排队处理')
    except Exception as e:
        return fail(e)


@app.route('/api/tasks/<int:tid>', methods=['GET', 'PUT', 'DELETE'])
@auth.require_auth
def api_task(tid):
    try:
        if request.method == 'GET':
            return ok(task=ts.get_task(request.current_user, tid))
        if request.method == 'PUT':
            return ok(task=ts.update_task(request.current_user, tid, request.get_json(force=True) or {}))
        ts.delete_task(request.current_user, tid)
        return ok(message='已删除')
    except PermissionError as e:
        return fail(e, 403)
    except Exception as e:
        return fail(e)


@app.route('/api/tasks/<int:tid>/cancel', methods=['POST'])
@auth.require_auth
def api_cancel(tid):
    t = db.q1('SELECT * FROM tasks WHERE id=?', (tid,))
    if not ts.can_view(request.current_user, t):
        return fail('无权操作', 403)
    controller.cancel_task(tid)
    return ok(message='已取消')


# ---------- 内容管理 ----------
@app.route('/api/tasks/<int:tid>/versions')
@auth.require_auth
def api_versions(tid):
    try:
        return ok(**cs.get_versions(request.current_user, tid))
    except PermissionError as e:
        return fail(e, 403)


@app.route('/api/versions/<int:vid>', methods=['PUT', 'DELETE'])
@auth.require_auth
def api_version(vid):
    try:
        if request.method == 'PUT':
            return ok(version=cs.update_version(request.current_user, vid, request.get_json(force=True) or {}))
        cs.delete_version(request.current_user, vid)
        return ok(message='已删除')
    except PermissionError as e:
        return fail(e, 403)
    except Exception as e:
        return fail(e)


@app.route('/api/tasks/<int:tid>/shot', methods=['POST'])
@auth.require_auth
def api_shot(tid):
    d = request.get_json(force=True) or {}
    import base64
    try:
        raw = base64.b64decode((d.get('data') or '').split(',')[-1])
    except Exception:
        return fail('图片数据无效')
    if not raw.startswith(b'\x89PNG'):
        return fail('仅支持 PNG 截图')
    try:
        return ok(version=cs.add_screenshot(request.current_user, tid, raw, d.get('name', '')))
    except PermissionError as e:
        return fail(e, 403)


@app.route('/api/tasks/<int:tid>/rerefine', methods=['POST'])
@auth.require_auth
def api_rerefine(tid):
    d = request.get_json(force=True) or {}
    try:
        cs.start_rerefine(request.current_user, tid, int(d.get('version_id') or 0),
                          d.get('prompt_id'), d.get('custom_prompt'), d.get('backend'))
        return ok(message='已提交再次整理')
    except Exception as e:
        return fail(e)


@app.route('/api/tasks/<int:tid>/align')
@auth.require_auth
def api_align(tid):
    try:
        return ok(tokens=cs.get_align(request.current_user, tid, request.args.get('sub_index', 0)))
    except PermissionError as e:
        return fail(e, 403)


@app.route('/api/versions/<int:vid>/ask', methods=['POST'])
@auth.require_auth
def api_version_ask(vid):
    d = request.get_json(force=True) or {}
    try:
        return ok(**cs.ask_version(request.current_user, vid, d.get('question'),
                                   d.get('backend'), d.get('history')))
    except PermissionError as e:
        return fail(e, 403)
    except ValueError as e:
        return fail(e)
    except Exception as e:
        logger.error(f'api_version_ask vid={vid}: {e}')
        return fail('模型回答失败：' + str(e)[:300])


# ---------- 参数、方案、提示词、词库 ----------
@app.route('/api/dict', methods=['GET', 'POST'])
@auth.require_admin
def api_dict():
    if request.method == 'GET':
        return ok(items=db.q('SELECT * FROM dict_items ORDER BY group_key, sort_no, id'))
    d = request.get_json(force=True) or {}
    if d.get('delete_id'):
        db.ex('DELETE FROM dict_items WHERE id=?', (d['delete_id'],))
    else:
        group, code, label = (d.get('group_key') or '').strip(), (d.get('code') or '').strip(), (d.get('label') or '').strip()
        if not group or not code or not label:
            return fail('分组、编码、名称必填')
        db.ex('''INSERT INTO dict_items(group_key,code,label,value,extra_json,sort_no,enabled,remark)
                 VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(group_key,code) DO UPDATE SET
                 label=excluded.label,value=excluded.value,extra_json=excluded.extra_json,
                 sort_no=excluded.sort_no,enabled=excluded.enabled,remark=excluded.remark''',
              (group, code, label, str(d.get('value') or ''), db.jdump(d.get('extra') or {}),
               int(d.get('sort_no') or 0), int(d.get('enabled', 1)), d.get('remark') or ''))
    auth.audit('edit_dict', '', d)
    return ok(items=db.q('SELECT * FROM dict_items ORDER BY group_key, sort_no, id'))


@app.route('/api/prompts', methods=['GET', 'POST'])
@auth.require_auth
def api_prompts():
    if request.method == 'POST' and request.current_user['role'] != 'admin':
        return fail('需要管理员权限', 403)
    if request.method == 'GET':
        return ok(prompts=db.q('SELECT * FROM prompts ORDER BY kind, sort_no, id'))
    d = request.get_json(force=True) or {}
    if d.get('delete_id'):
        db.ex('DELETE FROM prompts WHERE id=?', (d['delete_id'],))
    else:
        if not (d.get('name') or '').strip():
            return fail('提示词名称必填')
        if d.get('id'):
            db.ex('UPDATE prompts SET kind=?,name=?,description=?,system_prompt=?,user_template=?,sort_no=?,enabled=? WHERE id=?',
                  (d.get('kind', 'refine'), d['name'].strip(), d.get('description', ''),
                   d.get('system_prompt', ''), d.get('user_template', '{text}'),
                   int(d.get('sort_no') or 0), int(d.get('enabled', 1)), d['id']))
        else:
            db.ex('INSERT INTO prompts(kind,name,description,system_prompt,user_template,sort_no,enabled) VALUES(?,?,?,?,?,?,?)',
                  (d.get('kind', 'refine'), d['name'].strip(), d.get('description', ''),
                   d.get('system_prompt', ''), d.get('user_template', '{text}'),
                   int(d.get('sort_no') or 0), int(d.get('enabled', 1))))
    return ok(prompts=db.q('SELECT * FROM prompts ORDER BY kind, sort_no, id'))


@app.route('/api/schemes', methods=['GET', 'POST'])
@auth.require_auth
def api_schemes():
    if request.method == 'POST' and request.current_user['role'] != 'admin':
        return fail('需要管理员权限', 403)
    if request.method == 'GET':
        u = request.current_user
        rows = db.q('''SELECT s.*, cr.display_name AS creator_name, cr.role AS creator_role
                       FROM schemes s LEFT JOIN users cr ON cr.id=s.created_by
                       ORDER BY s.sort_no, s.id''')
        for s in rows:
            s['available'] = bool(ts.scheme_allowed(s, u))
            if not s['enabled']:
                s['unavailable_reason'] = '已停用'
            elif s['available']:
                s['unavailable_reason'] = ''
            elif s['limit_type'] == 'self':
                who = '管理员' if s.get('creator_role') == 'admin' else (s.get('creator_name') or '创建者')
                s['unavailable_reason'] = f'仅创建者「{who}」可用'
            elif s['limit_type'] == 'specified':
                s['unavailable_reason'] = '仅限指定用户使用'
            else:
                s['unavailable_reason'] = '无使用权限'
        return ok(schemes=rows)
    d = request.get_json(force=True) or {}
    if d.get('delete_id'):
        db.ex('DELETE FROM schemes WHERE id=?', (d['delete_id'],))
        return ok()
    if not (d.get('name') or '').strip():
        return fail('方案名称必填')
    args = (int(d.get('sort_no') or 0), d['name'].strip(), d.get('scene') or '会议整理',
            db.jdump(d.get('extract_cfg') or {}), db.jdump(d.get('asr_cfg') or {}),
            db.jdump(d.get('refine_cfg') or {}), int(d.get('enabled', 0)),
            d.get('limit_type') or 'self', db.jdump(d.get('allowed_user_ids') or []), db.now())
    if d.get('id'):
        db.ex('''UPDATE schemes SET sort_no=?,name=?,scene=?,extract_cfg_json=?,asr_cfg_json=?,
                 refine_cfg_json=?,enabled=?,limit_type=?,allowed_user_ids=?,updated_at=?,
                 created_by=COALESCE(created_by,?) WHERE id=?''',
              args + (request.current_user['id'], d['id']))
    else:
        db.ex('''INSERT INTO schemes(sort_no,name,scene,extract_cfg_json,asr_cfg_json,refine_cfg_json,
                 enabled,limit_type,allowed_user_ids,created_by,created_at,updated_at)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
              args[:9] + (request.current_user['id'], args[9], args[9]))
    auth.audit('edit_scheme', d.get('id'), d)
    return ok(schemes=db.q('SELECT * FROM schemes ORDER BY sort_no, id'))


def parse_terms_text(text):
    """逐行解析热词：'错误词=正确词' 为对照替换，仅填词则作 ASR 识别提示。"""
    pairs = []
    for no, raw in enumerate(str(text or '').splitlines(), 1):
        line = raw.strip().replace('＝', '=')
        if not line or line.startswith('#'):
            continue
        if '=' in line:
            a, b = line.split('=', 1)
            a, b = a.strip(), b.strip()
            if not a or not b:
                raise ValueError(f'第 {no} 行格式有误：「识别错误词=正确词」两侧均不能为空')
            pairs.append({'from': a, 'to': b})
        else:
            pairs.append({'from': line, 'to': ''})
    return pairs


@app.route('/api/glossaries', methods=['GET', 'POST'])
@auth.require_auth
def api_glossaries():
    u = request.current_user
    if request.method == 'GET':
        rows = db.q('SELECT * FROM glossaries WHERE enabled=1 ORDER BY scope_type, id')
        for g in rows:
            g['editable'] = ts.glossary_editable(g, u)
            g['allowed'] = ts.glossary_allowed(g, u)
            g['terms'] = db.q('SELECT source_word,target_word FROM glossary_terms WHERE glossary_id=? ORDER BY sort_no, id', (g['id'],))
            g['terms_text'] = '\n'.join(
                f"{t['source_word']}={t['target_word']}" if t['target_word'] else t['source_word']
                for t in g['terms'])
            g['scope_user_ids'] = [r['user_id'] for r in db.q('SELECT user_id FROM glossary_scope WHERE glossary_id=?', (g['id'],))]
        return ok(glossaries=[g for g in rows if g['allowed'] or u['role'] == 'admin'])
    d = request.get_json(force=True) or {}
    gid = d.get('id')
    if gid:
        g = db.q1('SELECT * FROM glossaries WHERE id=?', (gid,))
        if not ts.glossary_editable(g, u):
            return fail('共享词库仅管理员可修改', 403)
    elif u['role'] != 'admin' and d.get('scope_type', 'self') != 'self':
        return fail('普通用户只能创建仅本用户词库', 403)
    if d.get('delete_id'):
        g = db.q1('SELECT * FROM glossaries WHERE id=?', (d['delete_id'],))
        if not ts.glossary_editable(g, u):
            return fail('无权删除该词库', 403)
        db.ex('DELETE FROM glossaries WHERE id=?', (d['delete_id'],))
        return ok()
    name = (d.get('name') or '').strip()
    if not name:
        return fail('词库名称必填')
    if 'terms_text' in d:
        try:
            pairs = parse_terms_text(d.get('terms_text'))
        except ValueError as e:
            return fail(str(e))
    else:
        pairs = d.get('terms') or []
    scope = d.get('scope_type') or 'self'
    if u['role'] != 'admin':
        scope = 'self'
    if gid:
        db.ex('UPDATE glossaries SET name=?,enabled=?,scope_type=?,updated_at=? WHERE id=?',
              (name, int(d.get('enabled', 1)), scope, db.now(), gid))
    else:
        gid = db.ex('INSERT INTO glossaries(name,enabled,owner_id,scope_type,created_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                    (name, int(d.get('enabled', 1)), u['id'], scope, u['id'], db.now(), db.now()))
    if scope == 'specified':
        db.ex('DELETE FROM glossary_scope WHERE glossary_id=?', (gid,))
        for uid in d.get('scope_user_ids') or []:
            db.ex('INSERT OR IGNORE INTO glossary_scope(glossary_id,user_id) VALUES(?,?)', (gid, int(uid)))
    db.ex('DELETE FROM glossary_terms WHERE glossary_id=?', (gid,))
    for i, p in enumerate(pairs):
        a, b = str(p.get('from') or '').strip(), str(p.get('to') or '').strip()
        if a:
            db.ex('INSERT INTO glossary_terms(glossary_id,source_word,target_word,sort_no) VALUES(?,?,?,?)',
                  (gid, a, b, i))
    auth.audit('edit_glossary', gid, {'name': name, 'scope': scope})
    return ok(message='词库已保存')


# ---------- 仪表与用户 ----------
def _scope_user_id():
    """管理员看全部，普通用户仅本人。"""
    u = request.current_user
    return None if u['role'] == 'admin' else u['id']


@app.route('/api/admin/dashboard')
@auth.require_auth
def api_admin_dashboard():
    """仪表统计对所有登录用户开放；排队/日志列表仍按本人范围隔离。"""
    return ok(**monitor.dashboard())


@app.route('/api/admin/queue')
@auth.require_auth
def api_admin_queue():
    return ok(items=monitor.queue_list(_scope_user_id()))


@app.route('/api/admin/logs')
@auth.require_auth
def api_admin_logs():
    return ok(items=monitor.log_list(request.args.get('stage', ''), user_id=_scope_user_id()))


@app.route('/api/admin/audit')
@auth.require_admin
def api_admin_audit():
    return ok(items=db.q('SELECT * FROM audit_logs ORDER BY id DESC LIMIT 200'))


@app.route('/api/admin/users', methods=['GET', 'POST'])
@auth.require_admin
def api_admin_users():
    if request.method == 'GET':
        return ok(users=db.q('SELECT id,username,display_name,role,enabled,created_at,last_login_at FROM users ORDER BY id'))
    d = request.get_json(force=True) or {}
    if d.get('delete_id'):
        uid = int(d['delete_id'])
        if uid == request.current_user['id']:
            return fail('不能删除当前登录的管理员')
        for t in db.q("SELECT id FROM tasks WHERE owner_id=? AND status IN ('extracting','transcribing','refining')", (uid,)):
            controller.cancel_task(t['id'])
        db.ex('DELETE FROM users WHERE id=?', (uid,))
        db.ex('DELETE FROM sessions WHERE user_id=?', (uid,))
        ts.delete_user_data(uid)
        auth.audit('delete_user', uid)
        return ok()
    username = (d.get('username') or '').strip()
    if not username:
        return fail('用户名必填')
    if d.get('id'):
        db.ex('UPDATE users SET display_name=?,role=?,enabled=? WHERE id=?',
              (d.get('display_name') or '', d.get('role') or 'user', int(d.get('enabled', 1)), d['id']))
        if d.get('password'):
            pwd = str(d['password'])
            if len(pwd) < 6:
                return fail('密码至少 6 位')
            db.ex('UPDATE users SET password_hash=? WHERE id=?', (auth.hash_password(pwd), d['id']))
            auth.destroy_user_sessions(int(d['id']))
        auth.audit('edit_user', d['id'], {'username': username})
    else:
        pwd = str(d.get('password') or '')
        if len(pwd) < 6:
            return fail('请设置至少 6 位的初始密码')
        db.ex('INSERT INTO users(username,display_name,password_hash,role,enabled,created_at) VALUES(?,?,?,?,?,?)',
              (username, d.get('display_name') or '', auth.hash_password(pwd),
               d.get('role') or 'user', int(d.get('enabled', 1)), db.now()))
        auth.audit('create_user', username)
    return ok(users=db.q('SELECT id,username,display_name,role,enabled,created_at,last_login_at FROM users ORDER BY id'))


@app.route('/api/admin/users/<int:uid>/reset_pwd', methods=['POST'])
@auth.require_admin
def api_reset_pwd(uid):
    d = request.get_json(force=True) or {}
    pwd = str(d.get('password') or '')
    if len(pwd) < 6:
        return fail('新密码至少 6 位')
    db.ex('UPDATE users SET password_hash=? WHERE id=?', (auth.hash_password(pwd), uid))
    auth.destroy_user_sessions(uid)
    auth.audit('reset_password', uid)
    return ok(message='密码已重置，该用户需重新登录')


@app.route('/api/admin/unload', methods=['POST'])
@auth.require_admin
def api_unload():
    controller.unload_all()
    auth.audit('unload_models')
    return ok(message='模型已卸载')


# ---------- 管理员一键备份 ----------
@app.route('/api/admin/backups', methods=['GET', 'POST', 'DELETE'])
@auth.require_admin
def api_admin_backups():
    if request.method == 'GET':
        return ok(items=bkp.list_backups(), keep=bkp.KEEP_COUNT)
    if request.method == 'DELETE':
        d = request.get_json(force=True) or {}
        name = request.args.get('name') or d.get('name') or ''
        if not bkp.delete_backup(name):
            return fail('备份文件不存在或名称无效', 404)
        auth.audit('delete_backup', name)
        return ok(message='备份已删除', items=bkp.list_backups())
    try:
        item = bkp.create_backup()
    except Exception as e:
        logger.error(f'create backup failed: {e}')
        return fail('备份失败：' + str(e)[:200])
    detail = {'size': item['size'], 'skipped': item['skipped']}
    auth.audit('create_backup', item['name'], detail)
    msg = '备份完成' + (f"，{len(item['skipped'])} 个文件被占用已跳过" if item['skipped'] else '')
    return ok(item=item, items=bkp.list_backups(), message=msg)


@app.route('/api/admin/backups/<name>/download')
@auth.require_admin
def api_admin_backup_download(name):
    p = bkp.get_backup_path(name)
    if not p:
        return fail('备份文件不存在', 404)
    return send_file(str(p), as_attachment=True, download_name=name)


# ---------- 管理员文件管理 ----------
@app.route('/api/admin/files')
@auth.require_admin
def api_admin_files():
    return ok(**fm.list_files(
        category=request.args.get('category', ''),
        uid=request.args.get('uid') or 0,
        keyword=request.args.get('q', ''),
        page=request.args.get('page', 1),
        size=request.args.get('size', 30),
        sort=request.args.get('sort', 'time')))


@app.route('/api/admin/files/delete', methods=['POST'])
@auth.require_admin
def api_admin_files_delete():
    d = request.get_json(force=True) or {}
    try:
        item = fm.delete_file(d.get('rel', ''), request.current_user)
    except PermissionError as e:
        return fail(e, 403)
    except ValueError as e:
        return fail(e, 400)
    return ok(message='文件已删除', item=item)


@app.route('/api/health')
def api_health():
    return ok(status='running', queues=controller.queue_counts(), online=auth.online_count())


@app.route('/favicon.ico')
def favicon():
    return redirect('/static/img/favicon.svg', code=302)


def cleanup_sessions():
    """定期清理过期与孤儿会话，避免 sessions 表无限膨胀。"""
    idle = (datetime.now() - timedelta(minutes=auth.IDLE_MINUTES)).strftime('%Y-%m-%d %H:%M:%S')
    db.ex('''DELETE FROM sessions WHERE expires_at < ? OR last_seen_at < ?
             OR user_id NOT IN (SELECT id FROM users)''', (db.now(), idle))


def _session_cleanup_loop():
    while True:
        time.sleep(600)
        try:
            cleanup_sessions()
        except Exception as e:
            logger.error(f'cleanup sessions: {e}')


def cleanup_runtime_dirs():
    """清理 PyInstaller onefile 解压残留的 _MEIxxxxxx 目录，保留最新一个（当前 exe 正在使用）。"""
    try:
        dirs = sorted((p for p in ROOT.iterdir() if p.is_dir() and re.fullmatch(r'_MEI\d+', p.name)),
                      key=lambda p: p.stat().st_mtime, reverse=True)
        now = time.time()
        for p in dirs[1:]:
            if now - p.stat().st_mtime < 120:
                continue
            shutil.rmtree(p, ignore_errors=True)
    except Exception:
        pass


def main():
    cleanup_runtime_dirs()
    db.init_db()
    cleanup_sessions()
    controller.start()
    threading.Thread(target=_session_cleanup_loop, daemon=True).start()
    logger.info('LocalScribe started')
    logger.rotate_logs()
    port = int(os.environ.get('LS_PORT') or site_cfg().get('server_port') or 18768)
    args = sys.argv[1:]
    if '--no-browser' not in args:
        import webbrowser
        threading.Timer(1.5, lambda: webbrowser.open(f'http://127.0.0.1:{port}')).start()
    print(f'听记 LocalScribe 已启动: http://127.0.0.1:{port}  局域网: http://<本机IP>:{port}')
    serve(app, host='0.0.0.0', port=port, threads=8,
          max_request_body_size=app.config['MAX_CONTENT_LENGTH'])


if __name__ == '__main__':
    main()

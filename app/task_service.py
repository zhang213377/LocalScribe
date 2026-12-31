# coding=utf-8
"""任务服务：创建、编辑、删除、取消、筛选与全文检索。"""
from pathlib import Path
import shutil
import db
import auth
import logger
from paths import abs_data, rel_data, task_dir, user_dir, DATA_DIR
from scheduler import controller

STAGE_NAMES = {'extract': '音频提取', 'asr': '语音转录', 'refine': '内容整理'}
STATUS_NAMES = {'queued': '排队中', 'extracting': '正在提取音频',
                'transcribing': '正在转录文字', 'refining': '正在整理内容',
                'done': '已完成', 'cancelled': '已取消', 'failed': '失败'}


def can_view(user, task):
    return bool(task) and (user['role'] == 'admin' or task['owner_id'] == user['id'])


def scheme_allowed(scheme, user):
    if not scheme or not scheme['enabled']:
        return False
    lt = scheme['limit_type']
    if lt == 'all':
        return True
    if lt == 'self':
        return scheme.get('created_by') == user['id'] or user['role'] == 'admin'
    ids = db.jload(scheme.get('allowed_user_ids'), [])
    return user['id'] in ids or user['role'] == 'admin'


def glossary_allowed(g, user):
    if not g or not g['enabled']:
        return False
    st = g['scope_type']
    if st == 'all':
        return True
    if st == 'self':
        return g['owner_id'] == user['id'] or user['role'] == 'admin'
    ids = [r['user_id'] for r in db.q('SELECT user_id FROM glossary_scope WHERE glossary_id=?', (g['id'],))]
    return user['id'] in ids or user['role'] == 'admin'


def glossary_editable(g, user):
    if not g:
        return False
    if user['role'] == 'admin':
        return True
    return g['scope_type'] == 'self' and g['owner_id'] == user['id']


def build_snapshot(scheme, custom=None):
    ext = db.jload(scheme.get('extract_cfg_json') if scheme else None)
    asr = db.jload(scheme.get('asr_cfg_json') if scheme else None)
    ref = db.jload(scheme.get('refine_cfg_json') if scheme else None)
    snap = {'extract': ext, 'asr': asr, 'refine': ref}
    if custom:
        for k in ('extract', 'asr', 'refine'):
            if isinstance(custom.get(k), dict):
                snap[k] = {**snap[k], **custom[k]}
    return snap


def create_task(user, payload: dict, files: list):
    """files: [{'original_name':..., 'source_rel':..., 'duration_sec':...}]"""
    scheme = db.q1('SELECT * FROM schemes WHERE id=?', (payload.get('scheme_id'),)) if payload.get('scheme_id') else None
    if not scheme or not scheme_allowed(scheme, user):
        raise ValueError('处理方案不可用')
    # 校验每个上传源文件必须属于当前用户的 _upload 目录
    base = DATA_DIR.resolve()
    clean_files = []
    for f in files:
        rel = str(f.get('source_rel') or '')
        try:
            p = abs_data(rel)
            parts = p.relative_to(base).parts
        except Exception:
            raise ValueError('上传文件无效，请重新上传')
        if (len(parts) != 4 or parts[0] != 'users' or parts[1] != str(user['id'])
                or parts[2] != '_upload' or not p.is_file()):
            raise ValueError('上传文件无效或不属于当前用户，请重新上传')
        clean_files.append({**f, 'source_rel': rel_data(p)})
    files = clean_files
    snap = build_snapshot(scheme, payload.get('custom_cfg'))
    merged = bool(payload.get('merged')) and len(files) > 1
    tid = db.ex('''INSERT INTO tasks(owner_id,name,scene,scheme_id,scheme_name,scheme_snapshot_json,
                   status,current_stage,glossary_id,remark,custom_cfg_json,merged,source_count,
                   submit_at,queue_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (user['id'], str(payload.get('name') or '').strip() or '未命名任务',
                 payload.get('scene') or scheme['scene'], scheme['id'], scheme['name'], db.jdump(snap),
                 'queued', 'extract', payload.get('glossary_id') or None,
                 payload.get('remark') or '', db.jdump(payload.get('custom_cfg') or {}),
                 1 if merged else 0, len(files), db.now(), db.now()))
    task_dir(user['id'], tid)
    for i, f in enumerate(files):
        db.ex('''INSERT INTO task_files(task_id,sub_index,original_name,source_rel,duration_sec,status)
                 VALUES(?,?,?,?,?,?)''',
              (tid, i, f['original_name'], f['source_rel'], float(f.get('duration_sec') or 0), 'pending'))
    stages = ['extract', 'asr']
    if (snap.get('refine') or {}).get('enabled'):
        stages.append('refine')
    for st in stages:
        db.ex('INSERT INTO task_stages(task_id,stage,status) VALUES(?,?,?)', (tid, st, 'queued'))
    controller.enqueue_task(tid)
    auth.audit('create_task', tid, {'name': payload.get('name'), 'scheme': scheme['name'], 'files': len(files)})
    return tid


def update_task(user, tid, payload):
    t = db.q1('SELECT * FROM tasks WHERE id=?', (tid,))
    if not can_view(user, t):
        raise PermissionError('无权编辑该任务')
    if t['status'] != 'queued':
        raise ValueError('仅排队中的任务可以编辑')
    fields, args = [], []
    for key in ('name', 'scene', 'scheme_id', 'glossary_id', 'remark'):
        if key in payload:
            fields.append(f'{key}=?')
            args.append(payload[key] or None if key in ('scheme_id', 'glossary_id') else payload[key])
    if 'scheme_id' in payload and payload['scheme_id']:
        s = db.q1('SELECT * FROM schemes WHERE id=?', (payload['scheme_id'],))
        if not s or not scheme_allowed(s, user):
            raise ValueError('处理方案不可用')
        fields += ['scheme_name=?', 'scheme_snapshot_json=?']
        args += [s['name'], db.jdump(build_snapshot(s, payload.get('custom_cfg')))]
        # 同步阶段
        db.ex('DELETE FROM task_stages WHERE task_id=? AND status="queued"', (tid,))
        stages = ['extract', 'asr'] + (['refine'] if (db.jload(s['refine_cfg_json']).get('enabled')) else [])
        for st in stages:
            db.ex('INSERT INTO task_stages(task_id,stage,status) VALUES(?,?,?)', (tid, st, 'queued'))
    if fields:
        fields.append('updated_at=?')
        args.append(db.now())
        db.ex('UPDATE tasks SET ' + ', '.join(fields) + ' WHERE id=?', args + [tid])
        auth.audit('edit_task', tid, payload)
    return db.q1('SELECT * FROM tasks WHERE id=?', (tid,))


def delete_task(user, tid):
    t = db.q1('SELECT * FROM tasks WHERE id=?', (tid,))
    if not can_view(user, t):
        raise PermissionError('无权删除该任务')
    if t['status'] in ('extracting', 'transcribing', 'refining'):
        controller.cancel_task(tid)
    refs = [r['source_rel'] for r in db.q('SELECT source_rel FROM task_files WHERE task_id=?', (tid,))]
    db.ex('DELETE FROM tasks WHERE id=?', (tid,))
    db.ex('DELETE FROM task_logs WHERE task_id=?', (tid,))
    db.ex('DELETE FROM fts_contents WHERE task_id=?', (tid,))
    try:
        shutil.rmtree(task_dir(t['owner_id'], tid), ignore_errors=True)
    except Exception:
        pass
    # 同步清理上传源视频（确认无其他任务引用，且限定在 _upload 目录内）
    base = DATA_DIR.resolve()
    for rel in refs:
        if not rel:
            continue
        try:
            p = abs_data(rel)
            parts = p.relative_to(base).parts
            if len(parts) >= 4 and parts[0] == 'users' and parts[2] == '_upload':
                if not db.q1('SELECT 1 FROM task_files WHERE source_rel=? LIMIT 1', (rel,)):
                    p.unlink(missing_ok=True)
        except Exception:
            pass
    auth.audit('delete_task', tid, {'name': t['name']})


def delete_user_data(uid):
    """删除用户目录及全部上传/任务文件，清理无外键的 FTS 与运行日志。"""
    db.ex('DELETE FROM fts_contents WHERE owner_id=?', (uid,))
    db.ex('DELETE FROM task_logs WHERE user_id=?', (uid,))
    try:
        shutil.rmtree(user_dir(uid), ignore_errors=True)
    except Exception:
        pass


def _task_where(user, params):
    where, args = [], []
    if user['role'] != 'admin':
        where.append('t.owner_id=?')
        args.append(user['id'])
    elif params.get('owner_id'):
        where.append('t.owner_id=?')
        args.append(int(params['owner_id']))
    for k, col in [('status', 't.status'), ('scene', 't.scene'), ('scheme_id', 't.scheme_id')]:
        if params.get(k):
            where.append(f'{col}=?')
            args.append(params[k])
    if params.get('date_from'):
        where.append('substr(t.submit_at,1,10)>=?')
        args.append(params['date_from'])
    if params.get('date_to'):
        where.append('substr(t.submit_at,1,10)<=?')
        args.append(params['date_to'])
    kw = (params.get('keyword') or '').strip()
    if kw:
        if len(kw) >= 3:
            where.append('''(t.name LIKE ? OR t.remark LIKE ? OR EXISTS(
                SELECT 1 FROM fts_contents f WHERE f.task_id=t.id AND fts_contents MATCH ?))''')
            args += [f'%{kw}%', f'%{kw}%', '"' + kw.replace('"', '""') + '"']
        else:
            where.append('''(t.name LIKE ? OR t.remark LIKE ? OR EXISTS(
                SELECT 1 FROM task_versions v WHERE v.task_id=t.id AND v.content_text LIKE ?))''')
            args += [f'%{kw}%', f'%{kw}%', f'%{kw}%']
    return where, args


def count_tasks(user, params: dict):
    where, args = _task_where(user, params)
    sql = 'SELECT COUNT(*) n FROM tasks t JOIN users u ON u.id=t.owner_id'
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    return db.q1(sql, args)['n']


def list_tasks(user, params: dict):
    where, args = _task_where(user, params)
    sql = '''SELECT t.*, u.username, u.display_name,
             (SELECT COUNT(*) FROM task_versions v WHERE v.task_id=t.id AND v.kind='original') AS original_count,
             (SELECT COUNT(*) FROM task_versions v WHERE v.task_id=t.id AND v.kind='refined') AS refined_count
             FROM tasks t JOIN users u ON u.id=t.owner_id'''
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    sql += ' ORDER BY t.id DESC LIMIT ? OFFSET ?'
    limit = min(500, max(1, int(params.get('limit') or 100)))
    offset = max(0, int(params.get('offset') or 0))
    rows = db.q(sql, args + [limit, offset])
    for r in rows:
        r['status_name'] = STATUS_NAMES.get(r['status'], r['status'])
        st = db.q1('SELECT status,started_at,finished_at,message FROM task_stages WHERE task_id=? AND status="running"', (r['id'],))
        r['stage_detail'] = st
        r['can_edit'] = r['status'] == 'queued'
        r['can_cancel'] = r['status'] in ('extracting', 'transcribing', 'refining')
    return rows


def get_task(user, tid):
    t = db.q1('SELECT * FROM tasks WHERE id=?', (tid,))
    if not can_view(user, t):
        raise PermissionError('无权查看该任务')
    t['files'] = db.q('SELECT * FROM task_files WHERE task_id=? ORDER BY sub_index', (tid,))
    t['stages'] = db.q('SELECT * FROM task_stages WHERE task_id=? ORDER BY id', (tid,))
    t['status_name'] = STATUS_NAMES.get(t['status'], t['status'])
    return t

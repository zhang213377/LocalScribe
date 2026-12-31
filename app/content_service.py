# coding=utf-8
"""内容管理服务：版本树、在线编辑、截图、再整理、时间轴对齐。"""
import threading
import time
from datetime import datetime
from pathlib import Path
import db
import auth
import logger
from paths import task_dir, rel_data, abs_data
from task_service import can_view
from scheduler import controller


def get_versions(user, task_id):
    t = db.q1('SELECT * FROM tasks WHERE id=?', (task_id,))
    if not can_view(user, t):
        raise PermissionError('无权查看该任务')
    rows = db.q('SELECT * FROM task_versions WHERE task_id=? ORDER BY kind DESC, sort_no, id',
                (task_id,))
    for r in rows:
        r['url'] = '/api/view/' + r['file_rel'] if r['file_rel'] else ''
    files = db.q('SELECT * FROM task_files WHERE task_id=? ORDER BY sub_index', (task_id,))
    for f in files:
        f['source_url'] = '/api/view/' + f['source_rel'] if f['source_rel'] else ''
        f['audio_url'] = '/api/view/' + f['audio_rel'] if f['audio_rel'] else ''
    return {'task': t, 'versions': rows, 'files': files}


def update_version(user, vid, payload):
    v = db.q1('SELECT * FROM task_versions WHERE id=?', (vid,))
    if not v:
        raise ValueError('版本不存在')
    t = db.q1('SELECT * FROM tasks WHERE id=?', (v['task_id'],))
    if not can_view(user, t):
        raise PermissionError('无权修改该版本')
    if v['kind'] == 'original' and ('content_text' in payload or 'title' in payload):
        raise ValueError('原始资源不可修改')
    allowed = ('title', 'content_text')
    fields, args = [], []
    for k in allowed:
        if k in payload:
            fields.append(f'{k}=?')
            args.append(str(payload[k]))
    if fields:
        fields.append('updated_at=?')
        args.append(db.now())
        db.ex('UPDATE task_versions SET ' + ', '.join(fields) + ' WHERE id=?', args + [vid])
        p = abs_data(v['file_rel']) if v['file_rel'] else None
        if ('content_text' in payload and v['kind'] != 'shot' and p and p.exists()
                and p.suffix.lower() in ('.txt', '.md', '.srt')):
            p.write_text(db.q1('SELECT content_text FROM task_versions WHERE id=?', (vid,))['content_text'],
                         encoding='utf-8')
        db.sync_fts_version(vid)
        auth.audit('edit_version', vid, {'task_id': v['task_id'], 'fields': list(payload.keys())})
    return db.q1('SELECT * FROM task_versions WHERE id=?', (vid,))


def delete_version(user, vid):
    v = db.q1('SELECT * FROM task_versions WHERE id=?', (vid,))
    if not v:
        raise ValueError('版本不存在')
    t = db.q1('SELECT * FROM tasks WHERE id=?', (v['task_id'],))
    if not can_view(user, t):
        raise PermissionError('无权删除该版本')
    if v['kind'] == 'original':
        raise ValueError('原始资源不可删除')
    db.ex('DELETE FROM task_versions WHERE id=?', (vid,))
    db.ex('DELETE FROM fts_contents WHERE version_id=?', (vid,))
    if v['file_rel']:
        try:
            abs_data(v['file_rel']).unlink(missing_ok=True)
        except Exception:
            pass
    auth.audit('delete_version', vid, {'task_id': v['task_id'], 'title': v['title']})


def add_screenshot(user, task_id, image_bytes, default_name=''):
    t = db.q1('SELECT * FROM tasks WHERE id=?', (task_id,))
    if not can_view(user, t):
        raise PermissionError('无权操作该任务')
    tdir = task_dir(t['owner_id'], task_id)
    now = datetime.now()
    name = (default_name or '').strip() or f'截图{now.strftime("%H-%M-%S")}'
    if db.q1('SELECT 1 FROM task_versions WHERE task_id=? AND kind="shot" AND title=?', (task_id, name)):
        name = f'{name}+{now.strftime("%Y%m%d%H%M%S")}'
        if db.q1('SELECT 1 FROM task_versions WHERE task_id=? AND kind="shot" AND title=?', (task_id, name)):
            name += f'_{now.microsecond // 1000:03d}'
    fname = f'{now.strftime("%Y%m%d_%H%M%S")}_{len(image_bytes)}_{now.microsecond // 1000:03d}.png'
    p = tdir / 'shots' / fname
    p.write_bytes(image_bytes)
    sort = db.q1('SELECT COALESCE(MAX(sort_no),0)+1 n FROM task_versions WHERE task_id=? AND kind="shot"', (task_id,))['n']
    vid = db.ex('''INSERT INTO task_versions(task_id,kind,parent_id,sub_index,title,file_rel,
                   content_text,created_by,created_at,updated_at,sort_no)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                (task_id, 'shot', None, 0, name, rel_data(p), '',
                 user['id'], db.now(), db.now(), sort))
    auth.audit('add_screenshot', vid, {'task_id': task_id, 'title': name})
    return db.q1('SELECT * FROM task_versions WHERE id=?', (vid,))


def get_align(user, task_id, sub_index=0):
    t = db.q1('SELECT * FROM tasks WHERE id=?', (task_id,))
    if not can_view(user, t):
        raise PermissionError('无权查看该任务')
    return db.q('SELECT seq_no,text,start_sec,end_sec FROM align_tokens WHERE task_id=? AND file_sub_index=? ORDER BY seq_no',
                (task_id, int(sub_index)))


def start_rerefine(user, task_id, version_id, prompt_id=None, custom_prompt=None, backend=None):
    t = db.q1('SELECT * FROM tasks WHERE id=?', (task_id,))
    if not can_view(user, t):
        raise PermissionError('无权操作该任务')
    v = db.q1('SELECT * FROM task_versions WHERE id=? AND task_id=?', (version_id, task_id))
    if not v or v['kind'] == 'shot':
        raise ValueError('请选择有效的文字版本')
    p = db.q1('SELECT * FROM prompts WHERE id=?', (prompt_id,)) if prompt_id else None
    custom = (custom_prompt or '').strip()
    if custom:
        # textarea 内容即完整提示词，不再叠加所选提示词的 system_prompt，避免重复
        sys_prompt = ''
        tpl = custom if '{text}' in custom else custom + '\n\n{text}'
    else:
        sys_prompt = (p or {}).get('system_prompt') or '请根据用户要求整理以下文本，保持事实准确。'
        tpl = (p or {}).get('user_template') or '{text}'
    cfg = {r['key']: r['value'] for r in db.q('SELECT key,value FROM sys_settings')}
    from api_access import api_allowed
    snap = db.jload(t['scheme_snapshot_json'])
    ref = {**(snap.get('refine') or {}), 'enabled': True}
    if backend:
        ref['backend'] = backend
    eff_backend = ref.get('backend') or cfg.get('default_backend') or 'local'
    if eff_backend == 'api' and not api_allowed(user, cfg):
        raise PermissionError('当前账号未开放 API 整理后端，请选择本地模型')
    from api_client import build_messages
    messages = build_messages(sys_prompt, tpl, v['content_text'] or '')

    def run():
        controller.begin_rerefine(user['id'])
        t0 = time.time()
        start_at = db.now()
        result, message, vid, title = 'error', '', None, ''
        try:
            controller.emit(task_id, 'status', stage='refine', message='正在再次整理...')
            out = controller._generate(task_id, ref.get('backend') or cfg.get('default_backend') or 'local',
                                       messages, ref, snap)
            tdir = task_dir(t['owner_id'], task_id)
            now = datetime.now()
            stamp = now.strftime('%Y%m%d_%H%M%S')
            fp = tdir / 'versions' / f'{stamp}_{db.q1("SELECT COALESCE(MAX(id),0)+1 n FROM task_versions")["n"]}.txt'
            fp.write_text(out, encoding='utf-8')
            next_sort = db.q1('SELECT COALESCE(MAX(sort_no),0)+1 n FROM task_versions WHERE task_id=? AND kind="refined"', (task_id,))['n']
            title = f'内容整理{now.strftime("%Y%m%d%H%M%S")}'
            vid = db.ex('''INSERT INTO task_versions(task_id,kind,parent_id,sub_index,title,file_rel,
                           content_text,source_prompt,backend,created_by,created_at,updated_at,sort_no)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                        (task_id, 'refined', v['id'], 0, title, rel_data(fp), out,
                         (p or {}).get('name') or '自定义提示词', ref.get('backend'), user['id'],
                         db.now(), db.now(), next_sort))
            db.sync_fts_version(vid)
            result, message = 'ok', '再次整理完成：' + title
        except Exception as e:
            message = '再次整理失败：' + str(e)[:300]
            logger.error(f'rerefine task={task_id}: {message}')
        finally:
            db.ex('''INSERT INTO task_logs(task_id,user_id,username,task_name,scheme_name,stage,
                        submit_at,queue_at,wait_sec,start_at,end_at,duration_sec,result,message)
                     VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                  (task_id, user['id'], user['username'], t['name'], '再次整理', 'refine',
                   start_at, start_at, 0, start_at, db.now(), round(time.time() - t0, 1), result, message))
            if vid:
                try:
                    auth.audit('rerefine', vid, {'task_id': task_id, 'source_version': version_id}, user=user)
                except Exception as e:
                    logger.error(f'rerefine audit task={task_id}: {e}')
                controller.emit(task_id, 'rerefine_done', version_id=vid, title=title, message=message)
            else:
                controller.emit(task_id, 'error', message=message)
            controller.end_rerefine(user['id'])

    threading.Thread(target=run, daemon=True).start()
    return True


def ask_version(user, vid, question, backend=None, history=None):
    """基于指定文字版本内容的多轮 AI 问答（复用整理所用的本地/API 模型通道）。"""
    v = db.q1('SELECT * FROM task_versions WHERE id=?', (vid,))
    if not v:
        raise ValueError('版本不存在')
    if v['kind'] == 'shot':
        raise ValueError('截图资源不可提问')
    t = db.q1('SELECT * FROM tasks WHERE id=?', (v['task_id'],))
    if not can_view(user, t):
        raise PermissionError('无权访问该任务')
    q = str(question or '').strip()
    if not q:
        raise ValueError('请输入提问内容')
    if len(q) > 2000:
        raise ValueError('单次提问不能超过 2000 字')
    cfg = {r['key']: r['value'] for r in db.q('SELECT key,value FROM sys_settings')}
    snap = db.jload(t['scheme_snapshot_json'])
    ref = {**(snap.get('refine') or {}), 'enabled': True}
    if backend:
        ref['backend'] = backend
    eff_backend = ref.get('backend') or cfg.get('default_backend') or 'local'
    from api_access import api_allowed
    if eff_backend == 'api' and not api_allowed(user, cfg):
        raise PermissionError('当前账号未开放 API 模型，请选择本地模型')
    n_ctx = int(ref.get('n_ctx') or 32768)
    max_chars = max(4000, min(40000, int((n_ctx - 4096) * 1.3)))
    content = (v['content_text'] or '').strip()
    if len(content) > max_chars:
        content = content[:max_chars] + f'\n\n（资料过长，仅提供前 {max_chars} 字）'
    system = ('你是「听记」内容助手，请严格依据下方资料回答用户的问题；'
              '资料中没有依据的内容请明确说明「资料中未提及」，不要编造。'
              '回答使用中文，条理清晰，必要时分点说明。\n\n'
              '【当前资料：' + str(v['title'] or '整理内容') + '】\n' + content)
    messages = [{'role': 'system', 'content': system}]
    for item in (history or [])[-10:]:
        if not isinstance(item, dict):
            continue
        role = item.get('role')
        txt = str(item.get('content') or '').strip()
        if role in ('user', 'assistant') and txt:
            messages.append({'role': role, 'content': txt[:2000]})
    messages.append({'role': 'user', 'content': q})
    out = controller._generate(t['id'], eff_backend, messages, ref, snap)
    try:
        auth.audit('ai_ask', vid, {'task_id': t['id'], 'backend': eff_backend,
                                   'question': q[:120]}, user=user)
    except Exception as e:
        logger.error(f'ai_ask audit vid={vid}: {e}')
    return {'answer': out or '', 'backend': eff_backend, 'title': v['title'] or ''}

# coding=utf-8
"""管理员媒体文件管理：上传原始文件、提取音频、截图的清点、预览与删除。"""
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import db
import auth
from paths import DATA_DIR, abs_data, rel_data

CATEGORIES = ('upload', 'audio', 'shot')
CAT_LABELS = {'upload': '上传原始文件', 'audio': '提取的音频', 'shot': '截图'}
ACTIVE_STATUS = {'queued', 'extracting', 'transcribing', 'refining'}
UUID_PREFIX = re.compile(r'^[0-9a-f]{12}_')


def fmt_size(n: int) -> str:
    n = float(n or 0)
    if n < 1024:
        return f'{int(n)} B'
    if n < 1048576:
        return f'{n / 1024:.1f} KB'
    if n < 1073741824:
        return f'{n / 1048576:.2f} MB'
    return f'{n / 1073741824:.2f} GB'


def classify(rel: str):
    """仅允许 data/users 下的三类媒体文件，返回 (category, Path)；否则 (None, None)。"""
    try:
        p = abs_data(rel)
        parts = p.relative_to(DATA_DIR.resolve()).parts
    except Exception:
        return None, None
    if not parts or parts[0] != 'users':
        return None, None
    try:
        uid = int(parts[1])
    except (ValueError, IndexError):
        return None, None
    if len(parts) == 4 and parts[2] == '_upload':
        cat = 'upload'
    elif len(parts) == 5 and parts[2].isdigit() and parts[3] == 'source':
        cat = 'audio'
    elif len(parts) == 5 and parts[2].isdigit() and parts[3] == 'shots':
        cat = 'shot'
    else:
        return None, None
    if uid <= 0 or not p.is_file():
        return None, None
    return cat, p


def _collect():
    """扫描磁盘并关联数据库，返回全部媒体文件条目。"""
    users = {r['id']: (r['display_name'] or r['username']) for r in db.q('SELECT id,username,display_name FROM users')}
    tasks = {r['id']: r for r in db.q('SELECT id,name,owner_id,status,current_stage FROM tasks')}
    src_refs = defaultdict(list)
    aud_refs = defaultdict(list)
    for r in db.q('SELECT task_id,source_rel,audio_rel FROM task_files'):
        if r['source_rel']:
            src_refs[r['source_rel']].append(r['task_id'])
        if r['audio_rel']:
            aud_refs[r['audio_rel']].append(r['task_id'])
    shot_rows = {r['file_rel']: r for r in db.q("SELECT * FROM task_versions WHERE kind='shot' AND file_rel!=''")}

    items = []
    root = DATA_DIR / 'users'
    if not root.is_dir():
        return items
    for udir in root.iterdir():
        if not udir.is_dir():
            continue
        try:
            uid = int(udir.name)
        except ValueError:
            continue

        def add(p: Path, cat: str, tids, display_name=''):
            rel = rel_data(p)
            try:
                st = p.stat()
            except OSError:
                return
            size = st.st_size
            tids = [int(x) for x in dict.fromkeys(tids) if x in tasks]
            tid = tids[0] if tids else None
            t = tasks.get(tid) if tid else None
            owner = users.get(uid, f'用户#{uid}')
            active = [x for x in tids if tasks[x]['status'] in ACTIVE_STATUS]
            locked = bool(active) and (cat in ('upload', 'audio'))
            items.append({
                'rel': rel,
                'category': cat,
                'category_label': CAT_LABELS[cat],
                'name': display_name or p.name,
                'file_name': p.name,
                'size': size,
                'size_text': fmt_size(size),
                'owner_id': uid,
                'owner_name': owner,
                'task_id': tid,
                'task_name': t['name'] if t else '未关联任务',
                'task_ids': tids,
                'task_status': t['status'] if t else '',
                'orphan': not tids,
                'locked': locked,
                'lock_reason': (f'关联任务 #{active[0]} 正在处理中，暂不可删除' if locked else ''),
                'created_at': datetime.fromtimestamp(st.st_mtime).strftime('%Y-%m-%d %H:%M:%S'),
                'url': '/api/view/' + quote(rel, safe='/'),
                'download_url': '/api/download/' + quote(rel, safe='/'),
            })

        up = udir / '_upload'
        if up.is_dir():
            for p in up.iterdir():
                if p.is_file():
                    add(p, 'upload', src_refs.get(rel_data(p), []),
                        UUID_PREFIX.sub('', p.name))

        for tdir in udir.iterdir():
            if not tdir.is_dir() or not tdir.name.isdigit():
                continue
            tid = int(tdir.name)
            sdir = tdir / 'source'
            if sdir.is_dir():
                for p in sdir.iterdir():
                    if p.is_file():
                        add(p, 'audio', aud_refs.get(rel_data(p), []))
            shdir = tdir / 'shots'
            if shdir.is_dir():
                for p in shdir.iterdir():
                    if p.is_file():
                        shot = shot_rows.get(rel_data(p))
                        add(p, 'shot', [tid], shot['title'] if shot else '')
    return items


def list_files(category='', uid=0, keyword='', page=1, size=30, sort='time'):
    all_items = _collect()
    summary = {c: {'count': 0, 'size': 0, 'size_text': '0 B'} for c in CATEGORIES}
    total_size = 0
    for it in all_items:
        c = it['category']
        summary[c]['count'] += 1
        summary[c]['size'] += it['size']
        total_size += it['size']
    for c in CATEGORIES:
        summary[c]['size_text'] = fmt_size(summary[c]['size'])
    summary['total'] = {'count': len(all_items), 'size': total_size, 'size_text': fmt_size(total_size)}

    items = all_items
    if category in CATEGORIES:
        items = [x for x in items if x['category'] == category]
    if uid:
        items = [x for x in items if x['owner_id'] == uid]
    kw = str(keyword or '').strip().lower()
    if kw:
        items = [x for x in items if kw in (x['name'] + ' ' + x['file_name'] + ' ' +
                                           x['task_name'] + ' ' + x['owner_name']).lower()]
    if sort == 'size':
        items.sort(key=lambda x: x['size'], reverse=True)
    elif sort == 'name':
        items.sort(key=lambda x: (x['name'].lower(), x['rel']))
    else:
        items.sort(key=lambda x: x['created_at'], reverse=True)

    try:
        page = max(1, int(page))
        size = min(100, max(1, int(size)))
    except (ValueError, TypeError):
        page, size = 1, 30
    start = (page - 1) * size
    return {
        'items': items[start:start + size],
        'total': len(items),
        'page': page,
        'size': size,
        'pages': max(1, (len(items) + size - 1) // size),
        'summary': summary,
        'categories': CAT_LABELS,
    }


def delete_file(rel: str, operator=None):
    """删除媒体文件并同步清理数据库引用，返回被删条目信息。"""
    cat, p = classify(rel)
    if not cat:
        raise ValueError('文件不存在或不属于可管理的媒体范围')
    rel = rel_data(p)
    size = p.stat().st_size
    # 运行中任务占用保护
    if cat in ('upload', 'audio'):
        col = 'source_rel' if cat == 'upload' else 'audio_rel'
        tids = [r['task_id'] for r in db.q(
            f'SELECT task_id FROM task_files WHERE {col}=?', (rel,))]
        active = db.q1(
            'SELECT id,status FROM tasks WHERE id IN (%s) AND status IN (%s) LIMIT 1' %
            (','.join('?' * len(tids)) if tids else '0',
             ','.join('?' * len(ACTIVE_STATUS))),
            tids + sorted(ACTIVE_STATUS)) if tids else None
        if active:
            raise PermissionError(f'关联任务 #{active["id"]} 正在处理中，请稍后再删除')

    try:
        p.unlink(missing_ok=True)
    except OSError as e:
        raise ValueError(f'删除文件失败：{e}')

    if cat == 'upload':
        db.ex("UPDATE task_files SET source_rel='' WHERE source_rel=?", (rel,))
    elif cat == 'audio':
        db.ex("UPDATE task_files SET audio_rel='' WHERE audio_rel=?", (rel,))
    else:
        vids = [r['id'] for r in db.q("SELECT id FROM task_versions WHERE kind='shot' AND file_rel=?", (rel,))]
        for vid in vids:
            db.ex('DELETE FROM fts_contents WHERE version_id=?', (vid,))
        db.ex("DELETE FROM task_versions WHERE kind='shot' AND file_rel=?", (rel,))

    auth.audit('delete_media_file', rel, {'category': cat, 'size': size}, user=operator)
    return {'rel': rel, 'category': cat, 'size_text': fmt_size(size)}

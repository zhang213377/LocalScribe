# coding=utf-8
"""服务器状态与仪表统计。"""
import subprocess
from datetime import datetime
import psutil
import db
import auth

_gpu_cache = {'t': 0.0, 'data': None}


def gpu_info():
    import time
    now = time.time()
    if _gpu_cache['data'] is not None and now - _gpu_cache['t'] < 3:
        return _gpu_cache['data']
    info = {'name': '', 'used_mb': 0, 'total_mb': 0, 'util': 0, 'used_pct': 0}
    try:
        out = subprocess.check_output(
            ['nvidia-smi', '--query-gpu=name,memory.used,memory.total,utilization.gpu',
             '--format=csv,noheader,nounits'], stderr=subprocess.DEVNULL, timeout=5)
        parts = out.decode('utf-8', 'replace').strip().splitlines()[0].split(',')
        used_mb, total_mb = int(float(parts[1])), int(float(parts[2]))
        info = {'name': parts[0].strip(), 'used_mb': used_mb,
                'total_mb': total_mb, 'util': int(float(parts[3])),
                'used_pct': round(used_mb * 100 / total_mb) if total_mb else 0}
    except Exception:
        pass
    _gpu_cache['t'] = now
    _gpu_cache['data'] = info
    return info


def settings_map():
    return {r['key']: r['value'] for r in db.q('SELECT key,value FROM sys_settings')}


def queue_counts():
    from scheduler import controller
    return controller.queue_counts()


def dashboard(user_id=None):
    """管理员看全系统，普通用户仅看本人任务统计。"""
    own = ' AND user_id=?' if user_id is not None else ''
    own_t = ' AND t.owner_id=?' if user_id is not None else ''
    args_of = lambda stage: (stage, user_id) if user_id is not None else (stage,)
    st = {
        'users_total': db.q1('SELECT COUNT(*) n FROM users')['n'] if user_id is None else None,
        'users_online': auth.online_count() if user_id is None else None,
    }
    for stage in ('extract', 'asr', 'refine'):
        st[stage + '_total'] = db.q1('SELECT COUNT(*) n FROM task_logs WHERE stage=?' + own,
                                    args_of(stage))['n']
        st[stage + '_running'] = db.q1(
            "SELECT COUNT(*) n FROM task_stages s JOIN tasks t ON t.id=s.task_id WHERE s.stage=? AND s.status='running'" + own_t,
            args_of(stage))['n']
        st[stage + '_queued'] = db.q1(
            "SELECT COUNT(*) n FROM task_stages s JOIN tasks t ON t.id=s.task_id WHERE s.stage=? AND s.status='queued'" + own_t,
            args_of(stage))['n']
    from scheduler import controller
    if user_id is None:
        st['refine_running'] += controller.rerefine_running
    else:
        st['refine_running'] += controller.rerefine_users.get(user_id, 0)
    vm = psutil.virtual_memory()
    return {
        'is_admin': user_id is None,
        'stats': st,
        'server': {
            'gpu': gpu_info(),
            'mem_used_mb': round(vm.used / 1048576),
            'mem_total_mb': round(vm.total / 1048576),
            'mem_util': int(vm.percent),
            'cpu_util': int(psutil.cpu_percent(interval=None)),
        } if user_id is None else None,
        'queues': queue_counts(),
    }


def queue_list(user_id=None):
    sql = '''SELECT ts.id, t.owner_id, u.username, t.name AS task_name, t.scheme_name,
                   ts.stage, ts.status, t.submit_at, t.queue_at, ts.started_at
                   FROM task_stages ts JOIN tasks t ON t.id=ts.task_id
                   JOIN users u ON u.id=t.owner_id
                   WHERE ts.status IN ('queued','running')'''
    args = []
    if user_id is not None:
        sql += ' AND t.owner_id=?'
        args.append(user_id)
    sql += ' ORDER BY ts.id'
    rows = db.q(sql, args)
    names = {'extract': '音频提取', 'asr': '语音转录', 'refine': '内容整理'}
    now_dt = datetime.now()
    for r in rows:
        r['stage_name'] = names.get(r['stage'], r['stage'])
        r['status_name'] = '正在处理' if r['status'] == 'running' else '排队中'
        try:
            r['waited_sec'] = max(0, round((now_dt - datetime.strptime(r['queue_at'], '%Y-%m-%d %H:%M:%S')).total_seconds(), 1))
        except Exception:
            r['waited_sec'] = 0
    return rows


def log_list(stage='', limit=200, user_id=None):
    sql = 'SELECT * FROM task_logs'
    args = []
    cond = []
    if stage:
        cond.append('stage=?')
        args.append(stage)
    if user_id is not None:
        cond.append('user_id=?')
        args.append(user_id)
    if cond:
        sql += ' WHERE ' + ' AND '.join(cond)
    sql += ' ORDER BY id DESC LIMIT ?'
    args.append(int(limit))
    names = {'extract': '音频提取', 'asr': '语音转录', 'refine': '内容整理'}
    rows = db.q(sql, args)
    for r in rows:
        r['stage_name'] = names.get(r['stage'], r['stage'])
    return rows

# coding=utf-8
"""端到端冒烟自检：登录→方案→上传→三阶段任务→对齐→再整理→检索→清理。"""
import sys
import json
import time
import uuid
import urllib.request
import http.cookiejar
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
def _base_url():
    try:
        import sqlite3
        c = sqlite3.connect(str(ROOT / 'data' / 'localscribe.db'))
        r = c.execute("SELECT value FROM sys_settings WHERE key='server_port'").fetchone()
        c.close()
        if r and r[0]:
            return 'http://127.0.0.1:' + str(int(r[0]))
    except Exception:
        pass
    return 'http://127.0.0.1:18768'
BASE = _base_url()
cj = http.cookiejar.CookieJar()
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
PASS = 0
FAIL = 0


def check(label, cond, detail=''):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f'[PASS] {label} {detail}')
    else:
        FAIL += 1
        print(f'[FAIL] {label} {detail}')


def call(path, obj=None, method=None, timeout=600):
    data = None
    headers = {}
    if obj is not None:
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(BASE + path, data=data, headers=headers,
                                 method=method or ('POST' if data is not None else 'GET'))
    with op.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8', 'replace'))


def upload(path):
    boundary = '----LS' + uuid.uuid4().hex
    content = Path(path).read_bytes()
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{Path(path).name}"\r\n'
            f'Content-Type: application/octet-stream\r\n\r\n').encode('utf-8') + content + f'\r\n--{boundary}--\r\n'.encode('utf-8')
    req = urllib.request.Request(BASE + '/api/upload', data=body,
                                 headers={'Content-Type': 'multipart/form-data; boundary=' + boundary}, method='POST')
    with op.open(req, timeout=300) as r:
        return json.loads(r.read().decode('utf-8', 'replace'))


def main():
    sample = sys.argv[1] if len(sys.argv) > 1 else str(ROOT / 'data' / '_e2e_sample.mp4')
    if not Path(sample).is_file():
        print('用法：py -3.11 app/smoke_test.py <任意音视频文件路径>')
        print('（需先启动服务；默认示例 data/_e2e_sample.mp4 未随包提供）')
        return 2
    check('登录', call('/login', {'username': 'admin', 'password': 'admin123'})['ok'])
    me = call('/api/me')
    check('身份与角色', me['user']['role'] == 'admin')
    check('页首指标', 'online' in call('/api/header'))
    check('环境健康', call('/api/health')['status'] == 'running')

    # 创建只转录方案
    schemes = call('/api/schemes')['schemes']
    s = next((x for x in schemes if x['name'] == '__冒烟测试方案__'), None)
    sid = s['id'] if s else None
    call('/api/schemes', {
        'id': sid, 'name': '__冒烟测试方案__', 'scene': '会议整理', 'sort_no': 999,
        'extract_cfg': {'channel_map': '0-0'},
        'asr_cfg': {'precision': 'int4', 'language': 'auto', 'chunk_size': 40, 'memory_num': 1,
                    'temperature': 0.4, 'n_ctx': 2048, 'use_dml': True, 'use_vulkan': True, 'timestamp': True},
        'refine_cfg': {'enabled': False},
        'enabled': 1, 'limit_type': 'all', 'allowed_user_ids': [],
    })
    s = next(x for x in call('/api/schemes')['schemes'] if x['name'] == '__冒烟测试方案__')
    check('方案管理', s['enabled'] == 1)

    up = upload(sample)
    check('上传（调用自带 ffmpeg 探测时长）', up['ok'] and up['duration_sec'] > 0,
          f"{up.get('original_name')} {up.get('duration_sec')}s")

    tid = call('/api/tasks', {'name': '__冒烟测试任务__', 'scene': '会议整理',
                              'scheme_id': s['id'], 'uploads': [up]})['task_id']
    check('任务提交', tid > 0, f'task_id={tid}')
    t0 = time.time()
    status = ''
    while time.time() - t0 < 600:
        t = call(f'/api/tasks/{tid}')['task']
        status = t['status']
        if status in ('done', 'failed', 'cancelled'):
            break
        time.sleep(2)
    check('三阶段完成', status == 'done', f'status={status} elapsed={time.time()-t0:.1f}s')
    vs = call(f'/api/tasks/{tid}/versions')['versions']
    orig = [v for v in vs if v['kind'] == 'original']
    check('原始转录入库', len(orig) >= 1 and len(orig[0]['content_text']) > 5,
          f'chars={len(orig[0]["content_text"]) if orig else 0}')
    al = call(f'/api/tasks/{tid}/align?sub_index=0')['tokens']
    check('词级时间轴对齐', len(al) > 5, f'tokens={len(al)}')
    kw = orig[0]['content_text'][4:8] if orig and len(orig[0]['content_text']) > 8 else '的'
    sr = call('/api/tasks?keyword=' + urllib.parse.quote(kw))['tasks']
    check('全文检索', any(t['id'] == tid for t in sr), f'kw={kw} hits={len(sr)}')

    # 再整理（本地 4B）
    call('/api/tasks/' + str(tid) + '/rerefine',
         {'version_id': orig[0]['id'], 'backend': 'local', 'custom_prompt': '请简要总结：{text}'})
    t0 = time.time()
    refined = []
    while time.time() - t0 < 300:
        vs = call(f'/api/tasks/{tid}/versions')['versions']
        refined = [v for v in vs if v['kind'] == 'refined']
        if refined:
            break
        time.sleep(2)
    check('再整理生成新版本', len(refined) >= 1 and len(refined[0]['content_text']) > 10,
          f'chars={len(refined[0]["content_text"]) if refined else 0}')

    if refined:
        vid = refined[0]['id']
        check('版本改名', call(f'/api/versions/{vid}', {'title': '__改名测试__'}, 'PUT')['ok'])
        check('版本在线编辑', call(f'/api/versions/{vid}', {'content_text': '测试保存内容'}, 'PUT')['ok'])
        check('版本删除', call(f'/api/versions/{vid}', method='DELETE')['ok'])

    check('任务删除', call(f'/api/tasks/{tid}', method='DELETE')['ok'])
    call('/api/schemes', {'delete_id': s['id']})
    print(f'\n=== 冒烟结果: {PASS} PASS / {FAIL} FAIL ===')
    return 0 if FAIL == 0 else 1


if __name__ == '__main__':
    import urllib.parse
    raise SystemExit(main())

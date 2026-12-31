# coding=utf-8
"""三阶段任务调度器：音频提取 / 语音转录 / 内容整理，含互斥/共存与 SSE 事件。"""
import os
import sys
import time
import json
import functools
import queue
import threading
import subprocess
from pathlib import Path

import psutil
import db
import logger
import system_monitor as monitor
from paths import ROOT, FFMPEG, abs_data, task_dir, rel_data, DEFAULT_LOCAL_GGUF, MODEL_DIR

APP_DIR = Path(__file__).resolve().parent


class ProcHandle:
    """独立 JSON-over-stdio 子进程，reader 线程持续收集事件。"""
    def __init__(self, role: str):
        self.role = role
        self.proc = None
        self.events = queue.Queue()
        self.log_file = None
        self.task_id = None
        self.key = None
        self.lock = threading.RLock()
        self.busy_lock = threading.Lock()  # 同一 worker 串行使用，防止事件串台

    def acquire(self, task_id):
        self.busy_lock.acquire()
        with self.lock:
            self.task_id = task_id

    def release(self):
        with self.lock:
            self.task_id = None
        if self.busy_lock.locked():
            self.busy_lock.release()

    def start(self):
        if self.proc and self.proc.poll() is None:
            return
        self.events = queue.Queue()
        self.last_used = time.time()
        cmd = [sys.executable, '-u', str(APP_DIR / (self.role + '_worker.py'))]
        self.log_file = open(ROOT / 'logs' / (self.role + '_worker.log'), 'ab')
        self.proc = subprocess.Popen(
            cmd, cwd=str(ROOT), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self.log_file, text=True, encoding='utf-8', errors='replace', bufsize=1,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0)
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    self.events.put(json.loads(line))
                except Exception:
                    self.events.put({'type': 'log', 'message': line})
        except Exception:
            pass
        finally:
            self.events.put({'type': '__eof__'})

    def send(self, obj: dict):
        self.start()
        if self.proc.poll() is not None:
            raise RuntimeError(f'{self.role} 子进程已退出')
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + '\n')
        self.proc.stdin.flush()

    def read(self, timeout=1.0):
        try:
            return self.events.get(timeout=timeout)
        except queue.Empty:
            return None

    def kill(self):
        p = self.proc
        self.proc = None
        self.task_id = None
        self.key = None
        self.events = queue.Queue()
        if self.log_file:
            try:
                self.log_file.close()
            except Exception:
                pass
            self.log_file = None
        if p is None:
            return
        try:
            children = psutil.Process(p.pid).children(recursive=True)
        except Exception:
            children = []
        for c in children:
            try:
                c.kill()
            except Exception:
                pass
        try:
            p.kill()
            p.wait(timeout=3)
        except Exception:
            pass

    def alive(self):
        return self.proc is not None and self.proc.poll() is None


def _model_serial(fn):
    """串行占用模型推理资源，防止互斥模式下不同任务的 unload 互相打断。"""
    @functools.wraps(fn)
    def wrapped(self, *args, **kwargs):
        with self.model_lock:
            return fn(self, *args, **kwargs)
    return wrapped


class ModelController:
    def __init__(self):
        self.lock = threading.RLock()
        self.model_lock = threading.RLock()
        self.queues = {k: queue.Queue() for k in ('extract', 'asr', 'refine')}
        self.running = {'extract': 0, 'asr': 0, 'refine': 0}
        self.cancelled = set()
        self.handles = {
            'asr': ProcHandle('asr'),
            'llm': ProcHandle('llm'),
            'api': ProcHandle('api'),
        }
        self.extract_proc = None
        self.extract_task = None
        self.active_work = 0  # 包含再整理等异步任务
        self.rerefine_running = 0  # 再整理（独立异步任务，计入内容整理进行中）
        self.rerefine_users = {}  # user_id -> 进行中的再整理数
        self.started = False

    def begin_work(self):
        with self.lock:
            self.active_work += 1

    def end_work(self):
        with self.lock:
            self.active_work = max(0, self.active_work - 1)

    def begin_rerefine(self, user_id=None):
        with self.lock:
            self.rerefine_running += 1
            self.active_work += 1
            if user_id is not None:
                self.rerefine_users[user_id] = self.rerefine_users.get(user_id, 0) + 1

    def end_rerefine(self, user_id=None):
        with self.lock:
            self.rerefine_running = max(0, self.rerefine_running - 1)
            self.active_work = max(0, self.active_work - 1)
            if user_id is not None and self.rerefine_users.get(user_id, 0) > 0:
                self.rerefine_users[user_id] -= 1

    def emit(self, task_id, evt_type, **data):
        """事件钩子：前端使用轮询，保留方法签名供内部阶段通知扩展。"""
        return

    def start(self):
        if self.started:
            return
        self.started = True
        for name in ('extract', 'asr', 'refine'):
            threading.Thread(target=self._loop, args=(name,), daemon=True, name='q_' + name).start()
        threading.Thread(target=self._idle_unload, daemon=True).start()

    def queue_counts(self):
        with self.lock:
            counts = {k: self.queues[k].qsize() + self.running[k] for k in self.queues}
            counts['refine'] += self.rerefine_running
            return counts

    def enqueue_task(self, task_id: int):
        stages = db.q('SELECT stage FROM task_stages WHERE task_id=? AND status="queued" ORDER BY id',
                      (task_id,))
        if stages:
            self.enqueue_stage(task_id, stages[0]['stage'])

    def enqueue_stage(self, task_id, stage):
        if task_id in self.cancelled:
            return
        self.queues[stage].put((time.time(), int(task_id), stage))
        self.emit(task_id, 'status', stage=stage, message='已进入队列等待')

    def cancel_task(self, task_id: int):
        """标记取消并强杀该任务对应的子进程，即时中止。"""
        task_id = int(task_id)
        with self.lock:
            self.cancelled.add(task_id)
            for k, h in self.handles.items():
                if h.task_id == task_id:
                    logger.info(f'cancel kill handle={k} task={task_id}')
                    h.kill()
            if self.extract_task == task_id and self.extract_proc:
                try:
                    children = psutil.Process(self.extract_proc.pid).children(recursive=True)
                    for c in children:
                        try: c.kill()
                        except Exception: pass
                    self.extract_proc.kill()
                except Exception:
                    pass
        db.ex("UPDATE tasks SET status='cancelled', finish_at=? WHERE id=? AND status NOT IN ('done','failed','cancelled')",
              (db.now(), task_id))
        db.ex("UPDATE task_stages SET status='cancelled', finished_at=? WHERE task_id=? AND status IN ('queued','running')",
              (db.now(), task_id))
        self.emit(task_id, 'cancelled', message='任务已取消')
        logger.log_stage(task_id, 'cancel', result='cancelled', message='用户取消任务')

    def unload(self, role: str):
        with self.lock:
            h = self.handles.get(role)
            if h:
                h.kill()

    def unload_all(self):
        for role in ('asr', 'llm', 'api'):
            self.unload(role)

    def _idle_unload(self):
        while True:
            time.sleep(30)
            try:
                minutes = int(monitor.settings_map().get('idle_unload_minutes') or 10)
                if (minutes <= 0 or self.active_work > 0 or any(self.running.values())
                        or any(q.qsize() for q in self.queues.values())):
                    continue
                for role in ('asr', 'llm', 'api'):
                    h = self.handles[role]
                    if h.task_id is not None:
                        continue
                    if h.alive() and time.time() - getattr(h, 'last_used', 0) > minutes * 60:
                        logger.info(f'idle unload {role}')
                        h.kill()
            except Exception as e:
                logger.error(f'idle unload: {e}')

    def _loop(self, stage):
        while True:
            try:
                _, task_id, st = self.queues[stage].get(timeout=0.5)
            except queue.Empty:
                continue
            if task_id in self.cancelled or not db.q1('SELECT 1 FROM tasks WHERE id=?', (task_id,)):
                self.queues[stage].task_done()
                continue
            with self.lock:
                self.running[stage] += 1
            try:
                self._run_stage(task_id, stage)
            except Exception as e:
                if task_id in self.cancelled:
                    continue  # 用户主动取消属于正常操作，不记为错误
                logger.error(f'stage {stage} task={task_id}: {e}')
                if task_id not in self.cancelled:
                    db.ex("UPDATE task_stages SET status='failed', finished_at=?, message=? WHERE task_id=? AND stage=? AND status='running'",
                          (db.now(), str(e)[:500], task_id, stage))
                    db.ex("UPDATE task_stages SET status='failed', finished_at=?, message='前置阶段失败' WHERE task_id=? AND status='queued'",
                          (db.now(), task_id))
                    db.ex("UPDATE tasks SET status='failed', error_msg=?, finish_at=? WHERE id=?",
                          (str(e)[:500], db.now(), task_id))
                    logger.log_stage(task_id, stage, result='failed', message=str(e)[:500])
                    self.emit(task_id, 'error', message=str(e)[:500])
            finally:
                with self.lock:
                    self.running[stage] -= 1
                self.queues[stage].task_done()

    def _mark_stage(self, task_id, stage, status, **kw):
        sets = ', '.join(f'{k}=?' for k in kw)
        args = list(kw.values()) + [task_id, stage]
        db.ex(f'UPDATE task_stages SET status=?, {sets} WHERE task_id=? AND stage=?',
              [status] + args)

    def _run_stage(self, task_id, stage):
        t0 = time.time()
        t = db.q1('SELECT * FROM tasks WHERE id=?', (task_id,))
        if not t or task_id in self.cancelled:
            return
        q_at = t['queue_at']
        try:
            wait = max(0, (datetime.strptime(q_at, '%Y-%m-%d %H:%M:%S') - datetime.strptime(t['submit_at'], '%Y-%m-%d %H:%M:%S')).total_seconds())
        except Exception:
            wait = 0
        self._mark_stage(task_id, stage, 'running', started_at=db.now(), wait_sec=round(wait, 1))
        db.ex("UPDATE tasks SET status=?, current_stage=?, start_at=COALESCE(start_at,?) WHERE id=?",
              ({'extract': 'extracting', 'asr': 'transcribing', 'refine': 'refining'}[stage],
               stage, db.now(), task_id))
        self.emit(task_id, 'status', stage=stage, message={'extract': '正在提取音频', 'asr': '正在语音转录', 'refine': '正在整理内容'}[stage])

        if stage == 'extract':
            self._extract(task_id, t)
        elif stage == 'asr':
            self._asr(task_id, t)
        elif stage == 'refine':
            self._refine(task_id, t)

        dur = round(time.time() - t0, 1)
        self._mark_stage(task_id, stage, 'done', finished_at=db.now(), elapsed_sec=dur, message='完成')
        logger.log_stage(task_id, stage, result='ok', wait_sec=wait, duration_sec=dur)
        self.emit(task_id, 'status', stage=stage, message=f'完成「{stage}」，耗时 {dur}s')

        if task_id in self.cancelled:
            return
        nxt = {'extract': 'asr', 'asr': 'refine', 'refine': None}[stage]
        if nxt:
            row = db.q1('SELECT id FROM task_stages WHERE task_id=? AND stage=? AND status="queued"', (task_id, nxt))
            if row:
                self.enqueue_stage(task_id, nxt)
                return
        db.ex("UPDATE tasks SET status='done', current_stage='', finish_at=? WHERE id=?", (db.now(), task_id))
        self.emit(task_id, 'done', message='任务已完成')

    # ---------- 阶段一：音频提取 ----------
    def _extract(self, task_id, task):
        snap = db.jload(task['scheme_snapshot_json'])
        ext = snap.get('extract') or {}
        ch = ext.get('channel_map', '0-0')
        if ch == 'mix':
            af = 'pan=mono|c0=0.5*c0+0.5*c1'
        elif ch in ('0-0', '1-0'):
            af = f'channelmap={ch}'
        else:
            af = 'channelmap=0-0'
        files = db.q('SELECT * FROM task_files WHERE task_id=? ORDER BY sub_index', (task_id,))
        tdir = task_dir(task['owner_id'], task_id)
        for f in files:
            if task_id in self.cancelled:
                raise RuntimeError('任务已取消')
            src = abs_data(f['source_rel'])
            out = tdir / 'source' / f'{f["sub_index"]:02d}.wav'
            cmd = [FFMPEG, '-y', '-i', str(src), '-vn', '-af', af,
                   '-ar', '16000', '-ac', '1', '-acodec', 'pcm_s16le', str(out)]
            with self.lock:
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0)
                self.extract_proc = proc
                self.extract_task = task_id
            try:
                _, err = proc.communicate(timeout=7200)
                rc = proc.returncode
            finally:
                with self.lock:
                    self.extract_proc = None
                    self.extract_task = None
            if rc != 0 or not out.exists() or out.stat().st_size < 1000:
                raise RuntimeError('音频提取失败：' + (err or b'').decode('utf-8', 'replace')[-400:])
            db.ex('UPDATE task_files SET audio_rel=?, status="done" WHERE id=?', (rel_data(out), f['id']))
            self.emit(task_id, 'status', stage='extract', message=f'已提取音频：{f["original_name"]}')

    # ---------- 阶段二：语音转录 ----------
    @_model_serial
    def _asr(self, task_id, task):
        snap = db.jload(task['scheme_snapshot_json'])
        asr_cfg = snap.get('asr') or {}
        glossary = self._load_glossary(task.get('glossary_id'))
        if glossary:
            asr_cfg = {**asr_cfg, 'context': ' '.join(glossary[:40])}
        asr_cfg['channel_map'] = '0-0'
        h = self.handles['asr']
        mode = monitor.settings_map().get('model_coexist_mode', 'exclusive')
        if mode == 'exclusive':
            self.unload('llm')
            self.unload('api')
        key = json.dumps(asr_cfg, sort_keys=True, ensure_ascii=False)
        if not h.alive() or h.key != key:
            h.kill()
            h.start()
            h.key = key
        h.acquire(task_id)
        h.last_used = time.time()
        try:
            tdir = task_dir(task['owner_id'], task_id)
            files = db.q('SELECT * FROM task_files WHERE task_id=? ORDER BY sub_index', (task_id,))
            self.emit(task_id, 'status', stage='asr', message='正在加载 Qwen3-ASR-1.7B 识别引擎...')
            for f in files:
                if task_id in self.cancelled:
                    raise RuntimeError('任务已取消')
                audio = abs_data(f['audio_rel'])
                h.send({'type': 'transcribe', 'file_path': str(audio),
                        'name': f['original_name'], 'params': asr_cfg})
                chunks = []
                while True:
                    ev = h.read(timeout=1.0)
                    if ev is None:
                        if not h.alive():
                            raise RuntimeError('ASR 子进程异常退出')
                        continue
                    et = ev.get('type')
                    if et == 'status':
                        self.emit(task_id, 'status', stage='asr', message=ev.get('message', ''),
                                  progress=ev.get('progress'))
                    elif et == 'text':
                        chunks.append(ev.get('chunk') or '')
                        self.emit(task_id, 'text', chunk=ev.get('chunk') or '')
                    elif et == 'error':
                        raise RuntimeError(ev.get('message') or 'ASR 错误')
                    elif et == 'result':
                        self._save_original(task_id, task, f, ev, tdir)
                        break
                    elif et == '__eof__':
                        raise RuntimeError('ASR 子进程已结束')
                db.ex('UPDATE task_files SET status="done" WHERE id=?', (f['id'],))
        finally:
            h.release()

    def _save_original(self, task_id, task, f, ev, tdir):
        text = ev.get('text') or ''
        pairs = self._load_glossary_pairs(task.get('glossary_id'))
        if pairs:
            from api_client import apply_terms
            text = apply_terms(text, pairs)
        align = ev.get('align') or []
        if pairs:
            for it in align:
                it['text'] = it['text']  # 时间戳对齐文本保留原始发音对应
        sub = int(f['sub_index'])
        fname = f'{sub:02d}_{Path(f["original_name"]).stem}.txt'
        txt_path = tdir / 'output' / fname
        txt_path.write_text(text, encoding='utf-8')
        if ev.get('srt'):
            (tdir / 'output' / f'{sub:02d}_{Path(f["original_name"]).stem}.srt').write_text(
                ev['srt'], encoding='utf-8')
        (tdir / 'output' / f'{sub:02d}_{Path(f["original_name"]).stem}.align.json').write_text(
            json.dumps(align, ensure_ascii=False), encoding='utf-8')
        title = Path(f['original_name']).stem if task['merged'] else '原始转录'
        vid = db.ex('''INSERT INTO task_versions(task_id,kind,parent_id,sub_index,title,file_rel,
                       content_text,backend,created_by,created_at,updated_at,sort_no)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (task_id, 'original', None, sub, title, rel_data(txt_path),
                     text, 'Qwen3-ASR-1.7B', task['owner_id'], db.now(), db.now(), sub))
        with db.tx() as conn:
            conn.execute('DELETE FROM align_tokens WHERE task_id=? AND file_sub_index=?', (task_id, sub))
            for i, it in enumerate(align):
                conn.execute('INSERT INTO align_tokens(task_id,file_sub_index,seq_no,text,start_sec,end_sec) VALUES(?,?,?,?,?,?)',
                             (task_id, sub, i, it.get('text', ''), float(it.get('start', 0)), float(it.get('end', 0))))
        db.sync_fts_version(vid)
        self.emit(task_id, 'status', stage='asr', message=f'转录完成：{f["original_name"]}（{len(text)} 字）')

    def _load_glossary(self, gid):
        if not gid:
            return []
        return [r['source_word'] for r in db.q(
            'SELECT source_word FROM glossary_terms WHERE glossary_id=? ORDER BY LENGTH(source_word) DESC', (gid,))]

    def _load_glossary_pairs(self, gid):
        if not gid:
            return []
        return [{'from': r['source_word'], 'to': r['target_word']} for r in db.q(
            'SELECT source_word, target_word FROM glossary_terms WHERE glossary_id=? ORDER BY LENGTH(source_word) DESC', (gid,))]

    # ---------- 阶段三：内容整理 ----------
    def _refine(self, task_id, task):
        snap = db.jload(task['scheme_snapshot_json'])
        refine = snap.get('refine') or {}
        if not refine.get('enabled'):
            return
        if (refine.get('backend') or 'local') == 'api':
            from api_access import api_allowed
            owner = db.q1('SELECT * FROM users WHERE id=?', (task['owner_id'],))
            if not api_allowed(owner, monitor.settings_map()):
                raise PermissionError('任务所属账号未开放 API 整理后端')
        versions = db.q('SELECT * FROM task_versions WHERE task_id=? AND kind="original" ORDER BY sub_index',
                        (task_id,))
        full_text = '\n\n'.join(v['content_text'] or '' for v in versions)
        if not full_text.strip():
            raise RuntimeError('无转录内容可整理')
        prompt = db.q1('SELECT * FROM prompts WHERE id=?', (refine.get('prompt_id'),)) if refine.get('prompt_id') else None
        sys_prompt = (prompt or {}).get('system_prompt') or refine.get('system_prompt') or ''
        user_tpl = (prompt or {}).get('user_template') or refine.get('user_template') or '{text}'
        backend = refine.get('backend') or 'local'
        chunks = []
        from api_client import split_chunks
        chunk_chars = int(refine.get('chunk_chars') or 30000)
        for i, part in enumerate(split_chunks(full_text, chunk_chars)):
            if task_id in self.cancelled:
                raise RuntimeError('任务已取消')
            messages = []
            if sys_prompt.strip():
                messages.append({'role': 'system', 'content': sys_prompt.strip()})
            messages.append({'role': 'user', 'content': user_tpl.replace('{text}', part)})
            out = self._generate(task_id, backend, messages, refine, snap)
            chunks.append(out)
            self.emit(task_id, 'text', chunk=out)
        final = '\n\n'.join(chunks)
        tdir = task_dir(task['owner_id'], task_id)
        p = tdir / 'versions' / f'整理_{db.now().replace(" ", "_").replace(":", "")}.txt'
        p.write_text(final, encoding='utf-8')
        title = f'内容整理{datetime.now().strftime("%Y%m%d%H%M%S")}'
        vid = db.ex('''INSERT INTO task_versions(task_id,kind,parent_id,sub_index,title,file_rel,
                       content_text,source_prompt,backend,created_by,created_at,updated_at,sort_no)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (task_id, 'refined', None, 0, title, rel_data(p), final,
                     (prompt or {}).get('name') or '自定义', backend, task['owner_id'],
                     db.now(), db.now(), self._next_sort(task_id)))
        db.sync_fts_version(vid)
        self.emit(task_id, 'status', stage='refine', message=f'整理完成，生成 {len(final)} 字')

    @_model_serial
    def _generate(self, task_id, backend, messages, refine, snap):
        cfg = monitor.settings_map()
        if backend == 'api':
            h = self.handles['api']
            api_cfg = {
                'base_url': refine.get('api_base_url') or cfg.get('api_base_url', ''),
                'api_key': refine.get('api_key') or cfg.get('api_key', ''),
                'model': refine.get('api_model') or cfg.get('api_model', ''),
                'temperature': float(refine.get('temperature', 0.3)),
            }
            h.acquire(task_id)
            h.last_used = time.time()
            try:
                h.send({'type': 'api_generate', 'messages': messages, 'api_cfg': api_cfg})
                buf = []
                while True:
                    ev = h.read(timeout=1.0)
                    if ev is None:
                        if not h.alive():
                            raise RuntimeError('API 子进程异常退出')
                        continue
                    if ev.get('type') == 'token':
                        buf.append(ev.get('text') or '')
                        self.emit(task_id, 'token', text=ev.get('text') or '')
                    elif ev.get('type') == 'done':
                        break
                    elif ev.get('type') == 'error':
                        raise RuntimeError(ev.get('message') or 'API 整理失败')
                    elif ev.get('type') == '__eof__':
                        raise RuntimeError('API 子进程已结束')
                return ''.join(buf)
            finally:
                h.release()
        # 本地 GGUF
        h = self.handles['llm']
        gguf = refine.get('local_gguf') or cfg.get('local_gguf') or str(DEFAULT_LOCAL_GGUF)
        if not Path(gguf).is_absolute():
            gguf = str(ROOT / gguf)
        n_ctx = int(refine.get('n_ctx') or 32768)
        extra = str(refine.get('extra_args') or '')
        key = (gguf, n_ctx, extra)
        if monitor.settings_map().get('model_coexist_mode', 'exclusive') == 'exclusive':
            self.unload('asr')
        if not h.alive() or h.key != key:
            h.kill()
            h.start()
            h.send({'type': 'init', 'gguf_path': gguf, 'n_ctx': n_ctx, 'extra_args': extra})
            while True:
                ev = h.read(timeout=1.0)
                if ev is None:
                    if not h.alive():
                        raise RuntimeError('本地模型子进程异常退出')
                    continue
                if ev.get('type') == 'ready':
                    break
                if ev.get('type') == 'error':
                    raise RuntimeError(ev.get('message') or '本地模型加载失败')
                if ev.get('type') == '__eof__':
                    raise RuntimeError('本地模型子进程已结束')
                if ev.get('type') == 'status':
                    self.emit(task_id, 'status', stage='refine', message=ev.get('message', ''))
            h.key = key
        h.acquire(task_id)
        h.last_used = time.time()
        try:
            h.send({'type': 'generate', 'messages': messages,
                    'temperature': float(refine.get('temperature', 0.3)),
                    'max_tokens': int(refine.get('max_tokens', 0) or 0)})
            buf = []
            while True:
                ev = h.read(timeout=1.0)
                if ev is None:
                    if not h.alive():
                        raise RuntimeError('本地模型子进程异常退出')
                    continue
                if ev.get('type') == 'token':
                    buf.append(ev.get('text') or '')
                    self.emit(task_id, 'token', text=ev.get('text') or '')
                elif ev.get('type') == 'done':
                    break
                elif ev.get('type') == 'error':
                    raise RuntimeError(ev.get('message') or '本地整理失败')
                elif ev.get('type') == '__eof__':
                    raise RuntimeError('本地模型子进程已结束')
                elif ev.get('type') == 'status':
                    self.emit(task_id, 'status', stage='refine', message=ev.get('message', ''))
            return ''.join(buf)
        finally:
            h.release()

    def _next_sort(self, task_id):
        r = db.q1('SELECT COALESCE(MAX(sort_no),0)+1 n FROM task_versions WHERE task_id=? AND kind="refined"', (task_id,))
        return int(r['n'])


from datetime import datetime
controller = ModelController()

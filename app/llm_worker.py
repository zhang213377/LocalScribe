# coding=utf-8
"""本地 GGUF 文本模型独立子进程：由新版 llama-server（OpenAI 兼容接口）承载推理。

项目自带的 qwen_asr_gguf/inference/bin/llama.dll 为 b7798（2026-01），
不支持 Qwen3.5 的 qwen35 架构；本地文本模型改用 llama_bin/llama-server.exe
（b13791 Vulkan x64），既兼容新架构，又不影响 ASR 的旧版 DLL。

协议：stdin 逐行 JSON，stdout 逐行 JSON 事件。
"""
import os
import sys
import json
import time
import shlex
import socket
import codecs
import subprocess
import urllib.request
from pathlib import Path

try:
    import psutil
except ImportError:
    psutil = None

ROOT = Path(__file__).resolve().parent.parent
SERVER_EXE = ROOT / 'llama_bin' / 'llama-server.exe'
SERVER_LOG = ROOT / 'logs' / 'llama_server.log'
OUT = sys.stdout


def emit(kind, **data):
    OUT.write(json.dumps({'type': kind, **data}, ensure_ascii=False) + '\n')
    OUT.flush()


class ThinkFilter:
    """兜底过滤 <think>...</think> 段，支持流式跨块标签"""
    def __init__(self):
        self.buf = ''
        self.in_think = False

    def feed(self, s: str) -> str:
        self.buf += s
        out = ''
        while True:
            if self.in_think:
                idx = self.buf.find('</think>')
                if idx < 0:
                    keep = min(len(self.buf), 8)
                    self.buf = self.buf[-keep:]
                    return out
                self.buf = self.buf[idx + 8:]
                self.in_think = False
            else:
                idx = self.buf.find('<think>')
                if idx < 0:
                    keep = min(len(self.buf), 7)
                    safe = self.buf[:-keep] if len(self.buf) > keep else ''
                    self.buf = self.buf[len(safe):]
                    out += safe
                    return out
                out += self.buf[:idx]
                self.buf = self.buf[idx + 7:]
                self.in_think = True

    def flush(self) -> str:
        """流结束时释放缓冲区尾部的 7 个字符（避免吞掉正文结尾）"""
        out, self.buf = ('', '') if self.in_think else (self.buf, '')
        return out


_server = None
_server_port = None
_gguf_path = None
_n_ctx = 8192
_extra_args = ''


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(('127.0.0.1', port)) == 0


def _pick_port() -> int:
    for p in range(18766, 18781):
        if not _port_open(p):
            return p
    raise RuntimeError('本地模型服务端口 18766-18780 均被占用')


def _kill_tree(proc):
    if proc is None:
        return
    try:
        if psutil is not None:
            parent = psutil.Process(proc.pid)
            for child in parent.children(recursive=True):
                try:
                    child.kill()
                except Exception:
                    pass
    except Exception:
        pass
    try:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _stop_server():
    global _server, _server_port
    if _server is not None:
        _kill_tree(_server)
        _server = None
    _server_port = None


def _tail_log(n=20):
    try:
        lines = SERVER_LOG.read_text(encoding='utf-8', errors='replace').splitlines()
        return '\n'.join(lines[-n:])
    except Exception:
        return ''


def _health_ok(port: int) -> bool:
    try:
        req = urllib.request.Request(f'http://127.0.0.1:{port}/health', method='GET')
        with urllib.request.urlopen(req, timeout=3) as resp:
            return json.loads(resp.read().decode('utf-8')).get('status') == 'ok'
    except Exception:
        return False


def _extra_argv(raw: str):
    """解析用户自定义 llama-server 参数，仅允许以 - 开头的开关/参数"""
    raw = (raw or '').strip()
    if not raw:
        return []
    try:
        parts = shlex.split(raw, posix=False)
    except ValueError:
        parts = raw.split()
    return [p.strip('"\'') for p in parts if p.strip('"\'')]


# 投机解码相关参数：权重不含 MTP 头或当前后端不支持时可自动剥离
_SPEC_KEYS = {'--spec-type', '--spec-draft-n-max', '--spec-draft', '--draft', '--draft-n-max'}


def _strip_speculative(argv):
    """剥离投机解码参数及其取值，保留其他自定义参数（如 -ctk q8_0）"""
    out, i = [], 0
    while i < len(argv):
        tok = argv[i]
        if tok in _SPEC_KEYS:
            i += 2
            continue
        if any(tok.startswith(k + '=') for k in _SPEC_KEYS):
            i += 1
            continue
        out.append(tok)
        i += 1
    return out


def _build_plans(extra_argv):
    """按「保留全部参数 → 剥离投机 → 清空自定义参数 → 关闭 FlashAttention」顺序降级"""
    plans = []
    if extra_argv:
        plans.append((list(extra_argv), True, ''))
        no_spec = _strip_speculative(extra_argv)
        if no_spec != extra_argv:
            plans.append((no_spec, True, '投机解码参数不兼容，已自动关闭投机解码...'))
        if no_spec:
            plans.append(([], True, '自定义参数不兼容，已改用默认参数...'))
    else:
        plans.append(([], True, ''))
    plans.append(([], False, '加速参数不兼容，正在以兼容模式启动...'))
    # 去重，避免相同方案重复尝试
    uniq, seen = [], set()
    for argv, fa, tip in plans:
        key = (tuple(argv), fa)
        if key not in seen:
            seen.add(key)
            uniq.append((argv, fa, tip))
    return uniq


def _launch(port, path, n_ctx, extra_argv, use_fa=True):
    global _server, _server_port
    SERVER_LOG.parent.mkdir(parents=True, exist_ok=True)
    log = open(SERVER_LOG, 'ab')
    cmd = [
        str(SERVER_EXE),
        '-m', os.path.abspath(path),
        '--host', '127.0.0.1', '--port', str(port),
        '-c', str(n_ctx), '--parallel', '1',
        '-ngl', '99', '--no-webui',
    ]
    if use_fa:
        # Flash Attention：Vulkan/CUDA 下长上下文 prefill 可提速数十倍，输出等价
        cmd += ['-fa', 'on']
    cmd += extra_argv
    _server = subprocess.Popen(
        cmd, cwd=str(SERVER_EXE.parent),
        stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    log.close()
    _server_port = port


def init_model(req: dict):
    global _server, _server_port, _gguf_path, _n_ctx, _extra_args
    path = req.get('gguf_path') or ''
    if not path or not os.path.isfile(path):
        raise ValueError(f'本地 GGUF 模型文件不存在：{path}')
    if not SERVER_EXE.is_file():
        raise ValueError(f'未找到新版 llama-server.exe：{SERVER_EXE}')
    n_ctx = int(req.get('n_ctx', 8192))
    extra = (req.get('extra_args') or '').strip()
    extra_argv = _extra_argv(extra)

    if (_server is not None and _server.poll() is None
            and _gguf_path == path and _n_ctx == n_ctx
            and _extra_args == extra and _server_port):
        emit('ready', message='本地模型已就绪（复用）')
        return

    _stop_server()
    port = _pick_port()
    plans = _build_plans(extra_argv)
    emit('status', stage='loading', message=f'正在加载本地文本模型：{os.path.basename(path)}')
    _launch(port, path, n_ctx, plans[0][0], use_fa=plans[0][1])

    deadline = time.time() + 600
    plan_started = time.time()
    last_tip = time.time()
    plan_idx = 0
    plan_timeout = 120  # 单方案卡住（进程存活但端口不监听）时也要触发降级

    def advance(error_msg):
        nonlocal plan_idx, plan_started, last_tip
        plan_idx += 1
        if plan_idx >= len(plans):
            _stop_server()
            raise RuntimeError(error_msg)
        argv, fa, tip = plans[plan_idx]
        _stop_server()
        emit('status', stage='loading', message=tip or error_msg)
        _launch(port, path, n_ctx, argv, use_fa=fa)
        plan_started = time.time()
        last_tip = time.time()

    while time.time() < deadline:
        if _server.poll() is not None:
            advance('本地模型服务启动失败：' + _tail_log(12))
            continue
        if _health_ok(port):
            _gguf_path = path
            _n_ctx = n_ctx
            _extra_args = extra
            _, fa, tip = plans[plan_idx]
            if not fa:
                suffix = '（兼容模式）'
            elif tip:
                suffix = '（已自动降级：' + tip.rstrip('...') + '）'
            else:
                suffix = ''
            emit('ready', message=f'本地模型已加载{suffix}：{os.path.basename(path)}（端口 {port}）')
            return
        if time.time() - plan_started >= plan_timeout:
            advance(f'第 {plan_idx + 1}/{len(plans)} 套加载方案超过 {plan_timeout}s 未就绪，正在降级重试...')
            continue
        if time.time() - last_tip >= 20:
            last_tip = time.time()
            emit('status', stage='loading', message='正在加载本地文本模型（首次加载需 1~2 分钟）...')
        time.sleep(1)
    _stop_server()
    raise TimeoutError('本地模型加载超时（超过 10 分钟），请查看 logs/llama_server.log')


def _count_tokens(messages) -> int:
    """用 llama-server 的 /v1/tokenize 精确统计提示词 token 数"""
    total = 0
    for m in messages:
        content = m.get('content') or ''
        if not content:
            continue
        try:
            http_req = urllib.request.Request(
                f'http://127.0.0.1:{_server_port}/v1/tokenize',
                data=json.dumps({'content': content}, ensure_ascii=False).encode('utf-8'),
                headers={'Content-Type': 'application/json'},
                method='POST',
            )
            with urllib.request.urlopen(http_req, timeout=60) as resp:
                d = json.loads(resp.read().decode('utf-8'))
                total += int(d.get('n_tokens') or len(d.get('tokens') or []))
        except Exception:
            # 估算兜底：中文约 1.6 字符/token，其他约 3.5 字符/token
            cjk = sum(1 for ch in content if '\u4e00' <= ch <= '\u9fff')
            total += int(cjk / 1.6 + (len(content) - cjk) / 3.5)
    return total + 160  # chat template 与角色标记开销


def generate(req: dict):
    if _server is None or _server.poll() is not None or not _server_port:
        raise ValueError('本地模型尚未加载')

    messages = req.get('messages') or []
    prompt_tokens = _count_tokens(messages)
    room = max(512, _n_ctx - prompt_tokens - 256)
    cap = int(req.get('max_tokens', 0) or 0)
    if cap <= 0:
        # 自动模式：「内容整理」近似等长输出，按输入长度留足生成空间，且不超过上下文余量
        max_tokens = min(room, max(1024, int(prompt_tokens * 1.35)))
    else:
        max_tokens = min(room, cap)
    emit('status', stage='refining',
         message=f'本地模型输入 {prompt_tokens} tokens，生成上限 {max_tokens} tokens')
    payload = {
        'messages': messages,
        'temperature': float(req.get('temperature', 0.3)),
        'max_tokens': max_tokens,
        'stream': True,
        # Qwen3.5 默认开启思考，显式关闭以直接输出正文；其他模型会忽略该参数
        'chat_template_kwargs': {'enable_thinking': False},
    }
    http_req = urllib.request.Request(
        f'http://127.0.0.1:{_server_port}/v1/chat/completions',
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
    think_filter = ThinkFilter()
    full = []
    finish_reason = None
    n_tokens = 0
    t_gen = time.time()
    with urllib.request.urlopen(http_req, timeout=3600) as resp:
        for raw in resp:
            # 字节级增量解码，避免多字节 UTF-8 字符跨 HTTP 分块边界时出现乱码
            line = decoder.decode(raw).strip()
            if not line.startswith('data:'):
                continue
            data = line[5:].strip()
            if data == '[DONE]':
                break
            try:
                chunk = json.loads(data)
            except Exception:
                continue
            choices = chunk.get('choices') or []
            if not choices:
                continue
            finish_reason = choices[0].get('finish_reason') or finish_reason
            delta = choices[0].get('delta') or {}
            # 只取最终正文，忽略 reasoning_content（思考过程）
            piece = delta.get('content') or ''
            if piece:
                # llama-server 流式响应每个 content chunk 对应 1 个生成 token
                n_tokens += 1
                visible = think_filter.feed(piece)
                if visible:
                    full.append(visible)
                    emit('token', text=visible, tok=n_tokens)
    tail = decoder.decode(b'', final=True)
    if tail:
        visible = think_filter.feed(tail)
        if visible:
            full.append(visible)
            emit('token', text=visible, tok=n_tokens)
    rest = think_filter.flush()
    if rest:
        full.append(rest)
        emit('token', text=rest, tok=n_tokens)
    elapsed = round(time.time() - t_gen, 2)
    out_text = ''.join(full)
    # 校准：正常情况下每个 content chunk 对应 1 token；若后端合并 token 或启用 MTP，
    # 用 /v1/tokenize 精确值修正统计偏差（偏差超过 20% 才替换，避免额外开销常态化）
    if out_text:
        try:
            exact = _count_tokens([{'role': 'user', 'content': out_text}]) - 160
            if exact > 0 and abs(exact - n_tokens) > max(10, int(n_tokens * 0.2)):
                n_tokens = exact
        except Exception:
            pass
    avg_tok_s = round(n_tokens / elapsed, 1) if elapsed > 0 else 0.0
    if finish_reason == 'length':
        emit('status', stage='refining',
             message='⚠ 输出达到生成上限，可能未整理完：请调大本地上下文 n_ctx 或减小分段字数')
    emit('done', text=out_text, tokens=n_tokens,
         elapsed=elapsed, tok_s=avg_tok_s)


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        cmd = req.get('type')
        if cmd == 'shutdown':
            break
        try:
            if cmd == 'init':
                init_model(req)
            elif cmd == 'generate':
                generate(req)
        except Exception as e:
            import traceback
            traceback.print_exc(file=sys.stderr)
            emit('error', message=f'本地模型错误：{e}')
    _stop_server()


if __name__ == '__main__':
    main()

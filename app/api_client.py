# coding=utf-8
"""OpenAI 兼容 API 流式调用、长文本分段与热词替换。"""
import json
import re
import urllib.request
import codecs


def apply_terms(text: str, pairs) -> str:
    """长词优先单遍正则替换，避免链式二次改写；pairs 为 [{from,to}]。"""
    items = [(str(p.get('from') or '').strip(), str(p.get('to') or '').strip())
             for p in (pairs or []) if isinstance(p, dict)]
    items = [(a, b) for a, b in items if a and b]
    if not items:
        return text
    items.sort(key=lambda x: len(x[0]), reverse=True)
    pat = re.compile('|'.join(re.escape(a) for a, _ in items))
    mapping = dict(items)
    return pat.sub(lambda m: mapping[m.group(0)], text)


def call_api(messages, api_cfg, on_token=None, timeout=3600) -> str:
    base = (api_cfg.get('base_url') or '').strip().rstrip('/')
    key = (api_cfg.get('api_key') or '').strip()
    model = (api_cfg.get('model') or '').strip()
    if not base or not model:
        raise ValueError('API 地址或模型名未配置')
    if not base.startswith(('http://', 'https://')):
        raise ValueError('API 地址必须以 http:// 或 https:// 开头')
    url = base if base.endswith('/chat/completions') else base + '/chat/completions'
    body = {
        'model': model,
        'messages': messages,
        'temperature': float(api_cfg.get('temperature', 0.3)),
        'stream': True,
    }
    req = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json',
                 'Authorization': 'Bearer ' + (key or 'not-required')},
        method='POST')
    out = []
    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
    buf = ''
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        while True:
            chunk = resp.read(4096)
            if not chunk:
                break
            buf += decoder.decode(chunk)
            while '\n' in buf:
                line, buf = buf.split('\n', 1)
                line = line.strip()
                if not line.startswith('data:'):
                    continue
                data = line[5:].strip()
                if data == '[DONE]':
                    break
                try:
                    j = json.loads(data)
                except Exception:
                    continue
                choices = j.get('choices') or []
                if not choices:
                    continue
                piece = ((choices[0].get('delta') or {}).get('content')) or ''
                if piece:
                    out.append(piece)
                    if on_token:
                        on_token(piece)
            if buf.strip() == 'data: [DONE]':
                break
    return ''.join(out)


def split_chunks(text: str, chunk_chars: int = 30000):
    """按段落边界切分长文本，避免硬截断句子。"""
    chunk_chars = max(2000, int(chunk_chars or 30000))
    if len(text) <= chunk_chars:
        return [text]
    paras = text.split('\n')
    chunks, cur = [], []
    size = 0
    for p in paras:
        if size + len(p) + 1 > chunk_chars and cur:
            chunks.append('\n'.join(cur))
            cur, size = [], 0
        cur.append(p)
        size += len(p) + 1
    if cur:
        chunks.append('\n'.join(cur))
    return chunks


def build_messages(system_prompt: str, user_template: str, text: str):
    user = (user_template or '{text}').replace('{text}', text)
    msgs = []
    if (system_prompt or '').strip():
        msgs.append({'role': 'system', 'content': system_prompt.strip()})
    msgs.append({'role': 'user', 'content': user})
    return msgs

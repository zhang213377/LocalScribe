# coding=utf-8
"""OpenAI 兼容 API 整理独立子进程：可被父进程强杀，确保取消立即生效。
协议：stdin 逐行 JSON，stdout 逐行 JSON 事件。
"""
import sys
import json
import multiprocessing

sys.path.insert(0, __import__('os').path.dirname(__file__))
import api_client

OUT = sys.stdout


def emit(kind, **data):
    OUT.write(json.dumps({'type': kind, **data}, ensure_ascii=False) + '\n')
    OUT.flush()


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
        if cmd == 'api_generate':
            try:
                out = api_client.call_api(
                    req.get('messages') or [], req.get('api_cfg') or {},
                    on_token=lambda s: emit('token', text=s))
                emit('done', text=out)
            except Exception as e:
                emit('error', message=f'API 调用失败：{e}')


if __name__ == '__main__':
    multiprocessing.freeze_support()
    main()

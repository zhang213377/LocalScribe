# coding=utf-8
"""环境自检：依赖、自带 ffmpeg、模型、llama-server、SQLite FTS5。"""
import sys
import sqlite3
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import paths

CORE = ['flask', 'waitress', 'psutil', 'requests', 'numpy', 'onnxruntime',
        'gguf', 'pydub', 'srt', 'yaml', 'openai', 'httpx']


def main():
    ok = True
    print('=== 听记 LocalScribe 环境自检 ===')
    print('Python:', sys.version.split()[0], sys.executable)
    if sys.version_info < (3, 10):
        print('[FAIL] 需要 Python 3.10+')
        ok = False
    for m in CORE:
        try:
            __import__(m)
            print('[ OK ]', m)
        except Exception as e:
            print('[FAIL]', m, e)
            ok = False
    c = sqlite3.connect(':memory:')
    try:
        c.execute('CREATE VIRTUAL TABLE _t USING fts5(content, tokenize="trigram")')
        c.execute("INSERT INTO _t VALUES('会议纪要中文检索')")
        assert c.execute("SELECT count(*) FROM _t WHERE _t MATCH '中文检索'").fetchone()[0] == 1
        print('[ OK ] SQLite', sqlite3.sqlite_version, 'FTS5 trigram')
    except Exception as e:
        print('[FAIL] SQLite FTS5 trigram:', e)
        ok = False
    finally:
        c.close()
    for name, p in [('ffmpeg', paths.FFMPEG), ('ffprobe', paths.FFPROBE),
                    ('llama-server', paths.LLAMA_SERVER),
                    ('默认文本模型', paths.DEFAULT_LOCAL_GGUF)]:
        if Path(p).is_file():
            print('[ OK ]', name, p)
        else:
            print('[FAIL]', name, '缺失:', p)
            ok = False
    for f in ['qwen3_asr_llm.q4_k.gguf', 'qwen3_asr_encoder_frontend.int4.onnx',
              'qwen3_asr_encoder_backend.int4.onnx', 'qwen3_aligner_llm.q4_k.gguf',
              'qwen3_aligner_encoder_frontend.int4.onnx',
              'qwen3_aligner_encoder_backend.int4.onnx']:
        p = paths.MODEL_DIR / f
        if p.is_file():
            print('[ OK ]', f)
        else:
            print('[FAIL]', f, '缺失')
            ok = False
    print('=== 自检结果:', 'PASS' if ok else 'FAIL', '===')
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())

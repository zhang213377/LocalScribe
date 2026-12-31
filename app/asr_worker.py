# coding=utf-8
"""Qwen3-ASR-1.7B 独立转录子进程（含词/字级强制对齐时间戳）。
协议：stdin 逐行 JSON，stdout 逐行 JSON 事件。
"""
import os
import sys
import re
import json
import time
import math
import contextlib
import multiprocessing
import subprocess
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ROOT = APP_DIR.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(APP_DIR))
from paths import FFPROBE
from qwen_asr_gguf.inference import QwenASREngine, ASREngineConfig, AlignerConfig, exporters

OUT = sys.stdout

LANG_MAP = {
    'auto': None, '': None, 'zh': 'Chinese', 'zh-cn': 'Chinese', 'chinese': 'Chinese',
    'en': 'English', 'english': 'English', 'yue': 'Cantonese', 'cantonese': 'Cantonese',
    'ar': 'Arabic', 'de': 'German', 'fr': 'French', 'es': 'Spanish', 'pt': 'Portuguese',
    'id': 'Indonesian', 'it': 'Italian', 'ko': 'Korean', 'ru': 'Russian', 'th': 'Thai',
    'vi': 'Vietnamese', 'ja': 'Japanese', 'tr': 'Turkish', 'hi': 'Hindi', 'ms': 'Malay',
    'nl': 'Dutch', 'sv': 'Swedish', 'da': 'Danish', 'fi': 'Finnish', 'cs': 'Czech',
    'fil': 'Filipino', 'fa': 'Persian', 'el': 'Greek', 'ro': 'Romanian', 'hu': 'Hungarian',
    'mk': 'Macedonian',
}


def emit(kind, **data):
    OUT.write(json.dumps({'type': kind, **data}, ensure_ascii=False) + '\n')
    OUT.flush()


def probe_duration(path: Path):
    try:
        out = subprocess.check_output(
            [FFPROBE, '-v', 'error', '-show_entries', 'format=duration',
             '-of', 'default=noprint_wrappers=1:nokey=1', str(path)],
            stderr=subprocess.DEVNULL, timeout=30)
        return float(out.decode('utf-8', 'replace').strip())
    except Exception:
        return None


class StreamWriter:
    def __init__(self):
        self.buf = ''

    def write(self, s):
        if not s:
            return 0
        self.buf += s
        if '\n' in self.buf or len(self.buf) >= 12:
            emit('text', chunk=self.buf)
            self.buf = ''
        return len(s)

    def flush(self):
        if self.buf:
            emit('text', chunk=self.buf)
            self.buf = ''


def build_config(params: dict):
    model_dir = str(ROOT / 'model')
    precision = str(params.get('precision', 'int4') or 'int4')
    use_dml = bool(params.get('use_dml', True))
    use_vulkan = bool(params.get('use_vulkan', True))
    enable_aligner = bool(params.get('timestamp', True))
    chunk_size = float(params.get('chunk_size', 40))
    memory_num = int(params.get('memory_num', 1))
    n_ctx = int(params.get('n_ctx', 2048))

    ch = str(params.get('channel_map', '0-0') or '0-0')
    os.environ['QWEN_ASR_CHANNELMAP'] = '0-0' if ch == 'mix' else ch
    if not use_vulkan:
        os.environ['VK_ICD_FILENAMES'] = 'none'
    else:
        os.environ.pop('VK_ICD_FILENAMES', None)

    align_cfg = AlignerConfig(
        model_dir=model_dir,
        encoder_frontend_fn=f'qwen3_aligner_encoder_frontend.{precision}.onnx',
        encoder_backend_fn=f'qwen3_aligner_encoder_backend.{precision}.onnx',
        llm_fn='qwen3_aligner_llm.q4_k.gguf',
        use_dml=use_dml, n_ctx=n_ctx)
    cfg = ASREngineConfig(
        model_dir=model_dir,
        encoder_frontend_fn=f'qwen3_asr_encoder_frontend.{precision}.onnx',
        encoder_backend_fn=f'qwen3_asr_encoder_backend.{precision}.onnx',
        llm_fn='qwen3_asr_llm.q4_k.gguf',
        use_dml=use_dml, n_ctx=n_ctx, chunk_size=chunk_size,
        memory_num=memory_num, enable_aligner=enable_aligner,
        align_config=align_cfg, verbose=False)
    key = (model_dir, cfg.encoder_frontend_fn, cfg.use_dml, cfg.enable_aligner,
           cfg.n_ctx, cfg.chunk_size, cfg.memory_num, ch)
    return cfg, key


_engine = None
_engine_key = None


def run_transcribe(req: dict):
    global _engine, _engine_key
    params = req.get('params') or {}
    src = Path(req['file_path'])
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', Path(req.get('name') or src.name).name)
    cfg, key = build_config(params)
    duration = probe_duration(src)
    total_chunks = max(1, math.ceil(duration / cfg.chunk_size)) if duration else None

    if _engine is None or _engine_key != key:
        emit('status', stage='init', message='正在初始化 Qwen3-ASR-1.7B 引擎...')
        _engine = QwenASREngine(config=cfg)
        _engine_key = key
        emit('status', stage='ready', message='识别引擎已就绪')

    orig_decode = _engine._decode
    chunks_done = [0]

    def tracked_decode(*args, **kwargs):
        chunks_done[0] += 1
        pct = min(99, int(chunks_done[0] / total_chunks * 100)) if total_chunks else None
        emit('status', stage='transcribing', chunk=chunks_done[0],
             total_chunks=total_chunks, progress=pct,
             message=f'识别中：第 {chunks_done[0]} 片'
                     + (f' / 约 {total_chunks} 片' if total_chunks else ''))
        return orig_decode(*args, **kwargs)

    _engine._decode = tracked_decode
    t0 = time.time()
    try:
        with contextlib.redirect_stdout(StreamWriter()):
            res = _engine.transcribe(
                audio_file=str(src),
                language=LANG_MAP.get(str(params.get('language') or 'auto').strip().lower(),
                                      params.get('language') or None),
                context=params.get('context', ''),
                temperature=float(params.get('temperature', 0.4)),
            )
    finally:
        _engine._decode = orig_decode

    elapsed = round(time.time() - t0, 2)
    align = []
    if cfg.enable_aligner and res.alignment:
        align = [{'text': it.text, 'start': round(it.start_time, 3), 'end': round(it.end_time, 3)}
                 for it in res.alignment.items]
        srt = exporters.alignment_to_srt(res.alignment.items)
    else:
        srt = ''
    emit('result', name=name, text=res.text, align=align, srt=srt,
         elapsed=elapsed, duration=round(duration or 0, 2))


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
        if cmd == 'transcribe':
            try:
                run_transcribe(req)
            except Exception as e:
                emit('error', message=f'转录失败：{e}')
    if _engine is not None:
        try:
            _engine.shutdown()
        except Exception:
            pass


if __name__ == '__main__':
    multiprocessing.freeze_support()
    main()

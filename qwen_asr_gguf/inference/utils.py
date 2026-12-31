# coding=utf-8
import numpy as np
from typing import List, Optional

SUPPORTED_LANGUAGES: List[str] = [
    "Chinese",
    "English",
    "Cantonese",
    "Arabic",
    "German",
    "French",
    "Spanish",
    "Portuguese",
    "Indonesian",
    "Italian",
    "Korean",
    "Russian",
    "Thai",
    "Vietnamese",
    "Japanese",
    "Turkish",
    "Hindi",
    "Malay",
    "Dutch",
    "Swedish",
    "Danish",
    "Finnish",
    "Polish",
    "Czech",
    "Filipino",
    "Persian",
    "Greek",
    "Romanian",
    "Hungarian",
    "Macedonian"
]

def normalize_language_name(language: str) -> str:
    """
    将语言名称归一化为 Qwen3-ASR 使用的标准格式：
    首字母大写，其余小写（例如 'cHINese' -> 'Chinese'）。
    """
    if language is None:
        raise ValueError("language is None")
    s = str(language).strip()
    if not s:
        raise ValueError("language is empty")
    return s[:1].upper() + s[1:].lower()

def validate_language(language: str) -> None:
    """
    验证语言是否在支持列表中。
    """
    if language not in SUPPORTED_LANGUAGES:
        raise ValueError(f"Unsupported language: {language}. Supported: {SUPPORTED_LANGUAGES}")

def find_ffmpeg():
    """定位 ffmpeg 可执行文件"""
    import os
    import shutil
    from pathlib import Path

    env = os.environ.get('QWEN_ASR_FFMPEG')
    if env and Path(env).exists():
        return env
    root = Path(__file__).resolve().parents[2]
    for local in (root / 'ffmpeg' / 'bin' / 'ffmpeg.exe',
                  root / 'tools' / 'ffmpeg' / 'bin' / 'ffmpeg.exe',
                  root / 'bin' / 'ffmpeg.exe',
                  Path(r'D:\ffmpeg\bin\ffmpeg.exe'),
                  Path(r'C:\ffmpeg\bin\ffmpeg.exe')):
        if local.exists():
            return str(local)
    found = shutil.which('ffmpeg')
    if found:
        return found
    try:
        from pydub import AudioSegment
        if AudioSegment.converter and AudioSegment.converter != 'ffmpeg':
            return AudioSegment.converter
    except Exception:
        pass
    return 'ffmpeg'


def load_audio(audio_path, sample_rate=16000, start_second=None, duration=None,
               channel_map=None):
    """加载音频文件并转换为 16kHz 单声道 float32 PCM，支持按需加载指定片段。

    默认用 ffmpeg 的 channelmap=0-0 只取输入音频的第 0 声道，而不是把左右声道
    平均混合（pydub 的 -ac 1 / set_channels(1)）。某些录播设备输出的双声道
    近似反相，混合后信号会互相抵消导致识别失败，只取第 0 声道可避免该问题。

    channel_map（或环境变量 QWEN_ASR_CHANNELMAP）可选：
      '0-0'  只取第 0 声道（默认）
      '1-0'  只取第 1 声道
      'mix'  左右声道混合（传统 downmix）
      也可直接写 ffmpeg channelmap 表达式，如 '0-0|1-1'（再由本函数转单声道）
    """
    import os
    import subprocess

    if channel_map is None:
        channel_map = os.environ.get('QWEN_ASR_CHANNELMAP', '0-0')
    channel_map = str(channel_map).strip() or '0-0'

    ffmpeg = find_ffmpeg()
    cmd = [ffmpeg, '-v', 'error', '-nostdin', '-i', str(audio_path), '-vn']
    if start_second is not None:
        cmd += ['-ss', str(start_second)]
    if duration:
        cmd += ['-t', str(duration)]

    if channel_map.lower() in ('mix', 'downmix', 'auto', 'average'):
        cmd += ['-ac', '1']
    elif '|' in channel_map:
        cmd += ['-af', f'channelmap={channel_map}', '-ac', '1']
    else:
        cmd += ['-af', f'channelmap={channel_map}']

    cmd += ['-ar', str(sample_rate), '-acodec', 'pcm_s16le',
            '-f', 's16le', 'pipe:1']

    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              check=False)
        if proc.returncode == 0 and proc.stdout:
            audio = np.frombuffer(proc.stdout, dtype='<i2').astype(np.float32) / 32768.0
            return audio
        err = proc.stderr.decode('utf-8', 'replace').strip()
    except Exception as e:
        err = str(e)

    # 回退到原 pydub 路径，保证兼容性
    from pydub import AudioSegment
    load_kwargs = {
        "frame_rate": sample_rate,
        "channels": 1
    }
    if start_second is not None:
        load_kwargs['start_second'] = start_second
    if duration:
        load_kwargs['duration'] = duration

    audio_segment = AudioSegment.from_file(audio_path, **load_kwargs)
    bit_depth = audio_segment.sample_width * 8
    max_val = float(1 << (bit_depth - 1))

    audio = np.array(
        audio_segment
        .set_channels(1)
        .set_frame_rate(sample_rate)
        .get_array_of_samples(),
    ) / max_val

    return audio.astype(np.float32)

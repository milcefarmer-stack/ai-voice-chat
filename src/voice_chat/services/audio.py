"""音频容器小工具:16bit 单声道 PCM → WAV。"""

from __future__ import annotations

import struct


def pcm_to_wav(pcm: bytes, sample_rate: int, channels: int = 1, bits: int = 16) -> bytes:
    """16bit PCM → WAV 容器(云端上传 / speak.ps1 直接播放用)。"""
    header = b"RIFF"
    header += struct.pack("<I", 36 + len(pcm))
    header += b"WAVEfmt "
    header += struct.pack(
        "<IHHIIHH",
        16,
        1,
        channels,
        sample_rate,
        sample_rate * channels * bits // 8,
        channels * bits // 8,
        bits,
    )
    header += b"data"
    header += struct.pack("<I", len(pcm))
    return header + pcm

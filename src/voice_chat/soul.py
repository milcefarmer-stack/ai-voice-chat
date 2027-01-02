"""人设(soul.md)读写:项目根目录 soul.md 为准,缺失时回退 .env 的 SYSTEM_PROMPT。"""

from __future__ import annotations

from pathlib import Path

from .settings import PROJECT_ROOT

SOUL_PATH = PROJECT_ROOT / "soul.md"
MAX_SOUL_CHARS = 4000


class SoulError(ValueError):
    """人设内容不合法。"""


def load_soul(fallback: str, path: Path | None = None) -> str:
    """读人设文件;文件不存在或空白时用 fallback(.env 的 SYSTEM_PROMPT)。"""
    target = path or SOUL_PATH
    try:
        text = target.read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    return text or (fallback or "").strip()


def save_soul(text: str, path: Path | None = None) -> str:
    """保存人设文本,返回清理后的内容。"""
    cleaned = (text or "").strip()
    if not cleaned:
        raise SoulError("人设不能为空")
    if len(cleaned) > MAX_SOUL_CHARS:
        raise SoulError(f"人设太长(最多 {MAX_SOUL_CHARS} 字)")
    target = path or SOUL_PATH
    target.write_text(cleaned + "\n", encoding="utf-8")
    return cleaned

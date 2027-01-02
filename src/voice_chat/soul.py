"""人设(souls/*.md)读写:多个人设文件,当前生效的人设名记在 souls/active.txt。"""

from __future__ import annotations

from pathlib import Path

from .settings import PROJECT_ROOT

SOULS_DIR = PROJECT_ROOT / "souls"
LEGACY_SOUL_PATH = PROJECT_ROOT / "soul.md"
MAX_SOUL_CHARS = 4000
NAME_MAX_CHARS = 24
_BAD_NAME_CHARS = set('/\\:*?"<>|')
ACTIVE_FILE = "active.txt"


class SoulError(ValueError):
    """人设内容或名称不合法。"""


def _dir() -> Path:
    SOULS_DIR.mkdir(parents=True, exist_ok=True)
    return SOULS_DIR


def _clean_name(name: str) -> str:
    cleaned = (name or "").strip()
    if not cleaned:
        raise SoulError("人设名称不能为空")
    if len(cleaned) > NAME_MAX_CHARS:
        raise SoulError(f"人设名称太长(最多 {NAME_MAX_CHARS} 字)")
    if cleaned.startswith(".") or ".." in cleaned or any(c in _BAD_NAME_CHARS for c in cleaned):
        raise SoulError("人设名称不能含路径符号或以点开头")
    return cleaned


def _path(name: str) -> Path:
    return _dir() / f"{_clean_name(name)}.md"


def _write_active(name: str) -> None:
    (_dir() / ACTIVE_FILE).write_text(name, encoding="utf-8")


def notify_saved(name: str, text: str) -> str:
    """清理并校验人设正文,返回可落盘的内容。"""
    cleaned = (text or "").strip()
    if not cleaned:
        raise SoulError("人设不能为空")
    if len(cleaned) > MAX_SOUL_CHARS:
        raise SoulError(f"人设太长(最多 {MAX_SOUL_CHARS} 字)")
    _path(name)  # 校验名称
    return cleaned


def list_souls() -> list[dict]:
    """列出所有人设(name + content)。"""
    items: list[dict] = []
    for p in sorted(_dir().glob("*.md")):
        try:
            items.append({"name": p.stem, "content": p.read_text(encoding="utf-8").strip()})
        except OSError:
            continue
    return items


def active_name() -> str:
    """当前生效的人设名;记录无效时退回第一个。"""
    try:
        saved = (_dir() / ACTIVE_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        saved = ""
    if saved and _path(saved).is_file():
        return saved
    souls = list_souls()
    return souls[0]["name"] if souls else ""


def save_soul(name: str, text: str) -> dict:
    """新建或更新人设;当前没有有效 active 时自动设为当前。"""
    cleaned = notify_saved(name, text)
    _path(name).write_text(cleaned + "\n", encoding="utf-8")
    if not active_name():
        _write_active(_clean_name(name))
    return {"name": _clean_name(name), "content": cleaned}


def set_active(name: str) -> str:
    cleaned = _clean_name(name)
    if not _path(cleaned).is_file():
        raise SoulError("人设不存在")
    _write_active(cleaned)
    return cleaned


def delete_soul(name: str) -> str:
    """删除人设;删掉当前人设时切到剩下的第一个。"""
    cleaned = _clean_name(name)
    target = _path(cleaned)
    if not target.is_file():
        raise SoulError("人设不存在")
    target.unlink()
    if active_name() == cleaned:
        remaining = list_souls()
        _write_active(remaining[0]["name"] if remaining else "")
    return active_name()


def load_soul(fallback: str) -> str:
    """读当前生效的人设;没有 souls 时回退旧 soul.md,再回退 .env 的 SYSTEM_PROMPT。"""
    name = active_name()
    if name:
        try:
            text = _path(name).read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if text:
            return text
    try:
        legacy = LEGACY_SOUL_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        legacy = ""
    return legacy or (fallback or "").strip()

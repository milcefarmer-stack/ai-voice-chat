"""soul.md 人设读写 + /api/soul 接口测试。"""

import pytest

from voice_chat.soul import MAX_SOUL_CHARS, SoulError, load_soul, save_soul


def test_load_soul_falls_back_when_missing(tmp_path):
    assert load_soul("旧人设", tmp_path / "soul.md") == "旧人设"


def test_save_and_load_roundtrip(tmp_path):
    p = tmp_path / "soul.md"
    saved = save_soul("  你是小猫,叫豆豆。  ", p)
    assert saved == "你是小猫,叫豆豆。"
    assert load_soul("旧人设", p) == "你是小猫,叫豆豆。"


def test_save_rejects_empty_and_too_long(tmp_path):
    p = tmp_path / "soul.md"
    with pytest.raises(SoulError):
        save_soul("   ", p)
    with pytest.raises(SoulError):
        save_soul("x" * (MAX_SOUL_CHARS + 1), p)
    assert not p.exists()

"""souls/*.md 多个人设读写测试。"""

import pytest

import voice_chat.soul as soul_module
from voice_chat.soul import (
    MAX_SOUL_CHARS,
    SoulError,
    delete_soul,
    list_souls,
    load_soul,
    save_soul,
    set_active,
)


def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(soul_module, "SOULS_DIR", tmp_path / "souls")
    monkeypatch.setattr(soul_module, "LEGACY_SOUL_PATH", tmp_path / "soul.md")


def test_load_soul_falls_back_when_empty(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    assert load_soul("旧人设") == "旧人设"
    (tmp_path / "soul.md").write_text("旧文件人设", encoding="utf-8")
    assert load_soul("旧人设") == "旧文件人设"


def test_save_activates_first_and_lists(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    save_soul("pama", "  你是 PAMA。 ")
    save_soul("小猫", "你是一只猫。")
    names = [s["name"] for s in list_souls()]
    assert names == ["pama", "小猫"]
    assert load_soul("fallback") == "你是 PAMA。"
    assert soul_module.active_name() == "pama"


def test_switch_active_and_delete(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    save_soul("pama", "PAMA 人设")
    save_soul("小猫", "猫人设")
    assert set_active("小猫") == "小猫"
    assert load_soul("fallback") == "猫人设"
    # 删掉当前人设,自动切到剩下的
    assert delete_soul("小猫") == "pama"
    assert load_soul("fallback") == "PAMA 人设"
    # 删光后回退 fallback
    assert delete_soul("pama") == ""
    assert load_soul("fallback") == "fallback"


def test_save_rejects_bad_input(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    with pytest.raises(SoulError):
        save_soul("pama", "   ")
    with pytest.raises(SoulError):
        save_soul("pama", "x" * (MAX_SOUL_CHARS + 1))
    with pytest.raises(SoulError):
        save_soul("", "内容")
    with pytest.raises(SoulError):
        save_soul("../坏名字", "内容")
    assert list_souls() == []
    with pytest.raises(SoulError):
        set_active("不存在")

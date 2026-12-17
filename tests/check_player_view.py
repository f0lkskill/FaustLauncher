"""玩家只读视图的离线回归：不联网、不读取真实账号。"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.base.common import path_utils
from functions.base.player_core import player_view
from functions.base.player_core.player_view import (
    _load_item_names, _load_stage_chapters, format_player_overview)
from functions.base.player_core.user_player import PlayerProfile, PlayerSnapshot
from functions.web_update import translation_source as ts


def main():
    empty = format_player_overview(None, enabled=True)
    assert empty == {"ok": True, "available": False, "enabled": True}
    disabled = format_player_overview(None, enabled=False)
    assert disabled["available"] is False and disabled["enabled"] is False

    snapshot = PlayerSnapshot(
        PlayerProfile("tester", ("a", "b"), 7200, 1,
                      level=12, game_uid=99, exp=345, friend_code="FRIEND01"),
        "2026-12-17T00:00:00+00:00",
        identities=(1, 2, 3),
        egos=(4, 5),
        resources=(
            ("lunacy", 30),
            ("modules", 7),
            ("stamina", 11),
            ("item:1", 5),
            ("item:2", 30),
            ("item:11", 7),
            ("item:201", 9),
            ("item:999", 2),
        ),
        game_updated_at="2026-12-17T01:00:00+00:00",
        current_story_node=1234,
        stamina_recover_at="2026-12-17T02:00:00Z",
        story_subchapter_id=110,
        story_cleared_nodes=6,
        story_total_nodes=7,
        mail_count=3,
    )
    data = format_player_overview(
        snapshot, enabled=True,
        item_names={1: "付费狂气", 201: "纺锤"},
        chapter_names={110: {"chapter": "章节X", "title": "凝视之下"}})
    assert data["available"] and data["has_game_data"]
    assert data["profile"]["level"] == 12
    assert data["profile"]["game_uid"] == 99
    assert data["profile"]["friend_code"] == "FRIEND01"
    assert data["profile"]["achievements"] == 2
    assert data["identities"] == 3 and data["egos"] == 2
    assert data["core_resources"] == [
        {"key": "lunacy", "name": "狂气", "count": 30},
        {"key": "stamina", "name": "脑啡肽", "count": 11},
        {"key": "modules", "name": "脑啡肽模块", "count": 7},
    ]
    assert data["items"] == [
        {"id": 1, "name": "付费狂气", "count": 5},
        {"id": 201, "name": "纺锤", "count": 9},
        {"id": 999, "name": "物品 #999", "count": 2},
    ]
    assert data["current_story_node"] == 1234
    assert data["story_progress"] == {
        "subchapter_id": 110, "label": "章节X · 凝视之下",
        "cleared_nodes": 6, "total_nodes": 7,
    }
    assert data["stamina_recover_at"] == "2026-12-17T02:00:00Z"
    assert data["mail_count"] == 3

    legacy = PlayerSnapshot(PlayerProfile("old", (), None, 0), "t0")
    old = format_player_overview(legacy, enabled=True)
    assert old["available"] and not old["has_game_data"]
    assert old["profile"]["friend_code"] is None
    assert old["mail_count"] is None
    assert old["core_resources"] == [] and old["items"] == []
    assert old["identities"] is None and old["egos"] is None
    assert old["story_progress"] is None

    # 已确认的空集合应保留为 0，不能退化成未知。
    zero = PlayerSnapshot(PlayerProfile("new", (), None, 0), "t0",
                          identities=(), egos=(), resources=())
    empty_game = format_player_overview(zero, enabled=True)
    assert empty_game["identities"] == 0 and empty_game["egos"] == 0
    assert empty_game["has_game_data"] and empty_game["items"] == []

    # 汉化包 Items*.json 合并读取；StageChapterText*.json 解析章节标题。
    with tempfile.TemporaryDirectory() as tmp:
        lang = Path(tmp)
        (lang / "Items.json").write_text(json.dumps({"dataList": [
            {"id": 2, "name": "免费狂气"}, {"id": 201, "name": "纺锤"}]},
            ensure_ascii=False), encoding="utf-8")
        (lang / "Items-a1c9p1.json").write_text(json.dumps({"dataList": [
            {"id": 111, "name": "第8赛季提取券"}]}, ensure_ascii=False),
            encoding="utf-8")
        (lang / "StageChapterText.json").write_text(json.dumps({"dataList": [
            {"id": "chapter_n_110", "chapter": "章节X",
             "chapterNumber": "10", "chaptertitle": "凝视之下"}]},
            ensure_ascii=False), encoding="utf-8")
        names = _load_item_names(str(lang))
        assert names == {2: "免费狂气", 201: "纺锤", 111: "第8赛季提取券"}
        chapters = _load_stage_chapters(str(lang))
        assert chapters[110] == {"chapter": "章节X", "title": "凝视之下"}

    # 插件自定义汉化源不在 lang/ 下, 必须按来源目录读取; 目录缺失时回退内置。
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        custom_rel = Path("addons") / "LCTA_定期翻译插件" / "LCTA_AU"
        custom = root / custom_rel
        custom.mkdir(parents=True)
        (custom / "Items.json").write_text(json.dumps({"dataList": [
            {"id": 201, "name": "自定义纺锤"}]}, ensure_ascii=False),
            encoding="utf-8")
        builtin = root / "lang" / "LLC_zh-CN"
        builtin.mkdir(parents=True)
        (builtin / "Items.json").write_text(json.dumps({"dataList": [
            {"id": 201, "name": "内置纺锤"}]}, ensure_ascii=False),
            encoding="utf-8")
        old_sources = list(ts.extend_translate_source)
        old_root = path_utils.get_app_root
        path_utils.get_app_root = lambda create=True: str(root)
        try:
            ts.extend_translate_source[:] = [
                ts.CustomTranslateSource(custom_rel.as_posix(), "LCTA_AU")]
            assert Path(player_view._lang_dir()) == custom
            assert player_view._item_names() == {201: "自定义纺锤"}
            ts.extend_translate_source[:] = [
                ts.CustomTranslateSource("addons/not-exist/LCTA_AU", "LCTA_AU")]
            assert Path(player_view._lang_dir()) == builtin
            assert player_view._item_names() == {201: "内置纺锤"}
        finally:
            path_utils.get_app_root = old_root
            ts.extend_translate_source[:] = old_sources
    print("Passed player view checks")


if __name__ == "__main__":
    main()

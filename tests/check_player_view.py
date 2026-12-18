"""玩家只读视图的离线回归：不联网、不读取真实账号。"""
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.base.common import path_utils
from functions.base.player_core import player_view
from functions.base.player_core.player_view import (
    _load_item_details, _load_item_names, _load_stage_chapters,
    effective_stamina, format_player_overview, stamina_cap)
from functions.base.player_core.user_player import PlayerProfile, PlayerSnapshot
from functions.web_update import translation_source as ts


def main():
    empty = format_player_overview(None, enabled=True)
    assert empty == {"ok": True, "available": False, "enabled": True}
    disabled = format_player_overview(None, enabled=False)
    assert disabled["available"] is False and disabled["enabled"] is False

    snapshot = PlayerSnapshot(
        PlayerProfile("tester", ("a", "b"), 7200, 1,
                      level=12, game_uid=99, exp=345, friend_code="FRIEND01",
                      game_launches=42),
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
        item_names={1: "付费狂气", 2: "免费狂气", 3: "狂气",
                    11: "脑啡肽模块", 201: "纺锤"},
        item_details={201: {"name": "纺锤", "desc": "可兑换物品",
                            "flavor": "背景故事"}},
        chapter_names={110: {"chapter": "章节X", "title": "凝视之下"}},
        now=datetime(2026, 12, 17, 2, 25, tzinfo=timezone.utc))
    assert data["available"] and data["has_game_data"]
    assert data["profile"]["level"] == 12
    assert data["profile"]["game_uid"] == 99
    assert data["profile"]["friend_code"] == "FRIEND01"
    assert data["profile"]["achievements"] == 2
    assert data["profile"]["game_launches"] == 42
    assert data["identities"] == 3 and data["egos"] == 2
    # 云端恢复时间 02:00，基准 11，到 02:25 恢复 5 点，上限按 Lv.12 插值为 88。
    assert data["core_resources"] == [
        {"key": "lunacy", "name": "狂气", "count": 30},
        {"key": "stamina", "name": "脑啡肽", "count": 16},
        {"key": "modules", "name": "脑啡肽模块", "count": 7},
    ]
    assert data["stamina_as_of"] == "2026-12-17T02:25:00+00:00"
    assert data["stamina_max"] == 88 and data["stamina_recover_at"] == "2026-12-17T02:00:00Z"
    items = {row["id"]: row for row in data["items"]}
    # 付费/免费狂气合并为带 3.png 的「狂气」；脑啡肽模块保留 item:11。
    assert sorted(items) == [3, 11, 201, 999]
    assert items[3]["name"] == "狂气" and items[3]["count"] == 30
    assert items[11]["name"] == "脑啡肽模块"
    assert items[201] == {"id": 201, "name": "纺锤", "count": 9,
                          "desc": "可兑换物品", "flavor": "背景故事"}
    assert items[999]["name"] == "物品 #999"
    # 旧字段已移除，启动次数统一由 profile.game_launches 提供。
    # 已达上限时不继续增加；基准 02:05 对齐最近一次恢复点。
    at_ticks = format_player_overview(
        snapshot, enabled=True, now=datetime(2026, 12, 17, 2, 12,
                                            tzinfo=timezone.utc))
    assert at_ticks["core_resources"][1]["count"] == 13
    assert at_ticks["stamina_as_of"] == "2026-12-17T02:10:00+00:00"
    full = PlayerSnapshot(snapshot.profile, "t0",
                          resources=(("stamina", 88),),
                          stamina_recover_at="2026-12-17T02:00:00Z")
    assert effective_stamina(full, datetime(2026, 12, 18, tzinfo=timezone.utc))[0] == 88
    assert [stamina_cap(lv) for lv in (1, 8, 12, 21, 50, 86, 100, 300)] == [
        60, 80, 88, 105, 130, 145, 150, 216]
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
    assert old["profile"]["game_launches"] == 0
    assert old["mail_count"] is None
    assert old["core_resources"] == [] and old["items"] == []
    assert old["identities"] is None and old["egos"] is None
    assert old["story_progress"] is None
    assert old["stamina_as_of"] is None and old["stamina_max"] is None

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
            {"id": 2, "name": "免费狂气", "desc": "免费描述"},
            {"id": 201, "name": "纺锤", "flavor": "纺锤背景"}]},
            ensure_ascii=False), encoding="utf-8")
        (lang / "Items-a1c9p1.json").write_text(json.dumps({"dataList": [
            {"id": 111, "name": "第8赛季提取券", "desc": "提取券描述"}]},
            ensure_ascii=False), encoding="utf-8")
        (lang / "StageChapterText.json").write_text(json.dumps({"dataList": [
            {"id": "chapter_n_110", "chapter": "章节X",
             "chapterNumber": "10", "chaptertitle": "凝视之下"}]},
            ensure_ascii=False), encoding="utf-8")
        names = _load_item_names(str(lang))
        assert names == {2: "免费狂气", 201: "纺锤", 111: "第8赛季提取券"}
        details = _load_item_details(str(lang))
        assert details[2] == {"name": "免费狂气", "desc": "免费描述", "flavor": ""}
        assert details[201] == {"name": "纺锤", "desc": "", "flavor": "纺锤背景"}
        assert details[111]["desc"] == "提取券描述"
        chapters = _load_stage_chapters(str(lang))
        assert chapters[110] == {"chapter": "章节X", "title": "凝视之下"}

    # 物品图标：按物品 ID 匹配，x 为任意单字符通配；无图片物品隐藏。
    with tempfile.TemporaryDirectory() as tmp:
        art = Path(tmp)
        for name in ("201.png", "110x.png", "120x.png", "3.png"):
            (art / name).write_bytes(b"")
        assert player_view.find_item_icon(str(art), 201) == "../../assets/images/items/201.png"
        assert player_view.find_item_icon(str(art), 1101) == "../../assets/images/items/110x.png"
        assert player_view.find_item_icon(str(art), 1108) == "../../assets/images/items/110x.png"
        assert player_view.find_item_icon(str(art), 1207) == "../../assets/images/items/120x.png"
        assert player_view.find_item_icon(
            str(art), 201, "../../../assets/images/items/") == "../../../assets/images/items/201.png"
        assert player_view.find_item_icon(str(art), 110) == ""
        assert player_view.find_item_icon(str(art), 1110) == ""
        assert player_view.find_item_icon(str(art), 999) == ""
        # 精确文件名优先于通配文件。
        (art / "1201.png").write_bytes(b"")
        assert player_view.find_item_icon(str(art), 1201) == "../../assets/images/items/1201.png"
        raw_view = {"ok": True, "items": [
            {"id": 201, "name": "纺锤", "count": 9},
            {"id": 999, "name": "无图物品", "count": 2},
            {"id": 1207, "name": "自选箱", "count": 1},
        ]}
        with_icons = player_view.attach_item_icons(
            raw_view, str(art), "../../../assets/images/items/")
        assert with_icons["items"] == [
            {"id": 201, "name": "纺锤", "count": 9,
             "icon": "../../../assets/images/items/201.png"},
            {"id": 1207, "name": "自选箱", "count": 1,
             "icon": "../../../assets/images/items/120x.png"},
        ]
        assert len(raw_view["items"]) == 3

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

"""初始化时用官方玩家数据补齐两个线上成就。

- ``ach_enkephalin_100``（满分脑啡肽）：脑啡肽当前值达到 100
- ``ach_story_10_4``（西西弗斯）：主线进度到达第十章

这两个成就以前只能靠游戏内存/战斗事件判定，链路不完整时永远无法完成；
现在玩家数据链路已经把官方快照落库，成就监听初始化时读取一次即可。

章节编号来自 ``mainChapterStateList`` 的 100 段 subchapter id：
第一章从 101 开始，第十章即 110 起。
"""


#: 脑啡肽成就阈值
ENKEPHALIN_THRESHOLD = 100
#: 第十章对应的 subchapter id 起点
STORY_CHAPTER_10 = 110


def read_official_seed():
    """从最近一次落库的官方快照提取脑啡肽与章节进度。

    Returns:
        dict: ``{"enkephalin": int, "story_subchapter_id": int}`` 的子集；
        没有可用快照时返回空字典。脑啡肽按当前时刻的离线恢复推算。
    """
    from functions.base.player_core.player_view import effective_stamina
    from functions.base.player_core.user_player import read_cached_snapshot

    snapshot = read_cached_snapshot()
    if snapshot is None or snapshot.resources is None:
        return {}

    seed = {}
    try:
        stamina, _maximum, _as_of = effective_stamina(snapshot)
    except Exception:
        stamina = None
    if stamina is not None:
        seed["enkephalin"] = int(stamina)
    if snapshot.story_subchapter_id is not None:
        seed["story_subchapter_id"] = int(snapshot.story_subchapter_id)
    return seed


def apply_official_seed(seed):
    """把官方值应用到成就列表，返回本次新增解锁的成就。

    Args:
        seed: :func:`read_official_seed` 的返回值。

    Returns:
        list: 本次因为官方数据而解锁的成就实例（已解锁的不重复计入）。
    """
    if not isinstance(seed, dict):
        return []
    from functions.achievement.achievements import achievements

    enkephalin = seed.get("enkephalin")
    story = seed.get("story_subchapter_id")
    enkephalin_hit = (type(enkephalin) is int
                      and enkephalin >= ENKEPHALIN_THRESHOLD)
    story_hit = type(story) is int and story >= STORY_CHAPTER_10

    unlocked = []
    for ach in achievements:
        if getattr(ach, "unlocked", False):
            continue
        ach_id = str(getattr(ach, "id", "") or "")
        if ach_id == "ach_enkephalin_100" and enkephalin_hit:
            ach.detail = f"官方数据：脑啡肽 {enkephalin}"
        elif ach_id == "ach_story_10_4" and story_hit:
            ach.detail = f"官方数据：主线第十章（subchapter {story}）"
        else:
            continue
        ach.mark_unlocked()
        unlocked.append(ach)
    return unlocked


def seed_official_achievements():
    """初始化入口：读取一次官方数据并立即判定。"""
    return apply_official_seed(read_official_seed())

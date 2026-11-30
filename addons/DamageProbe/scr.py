"""开发插件：观察 BattleUnitModel::OnTryTakeHpDamage。

依赖 WarpHook 的 ``game.watch_take_hp_damage()``（事件 34）。启用后等宿主就绪，
挂上只读钩子，并把每条事件打印到控制台。不做任何改写，只用于确认「绝对 HP
伤害是否也经过 OnTryTakeHpDamage」：若打不到，再考虑扩 13 参 thunk 直接挂
``TakeAbsHpDamage`` 本体。

事件字段（WarpHook v0.9.89+）：
    a = 受伤单位 instance id
    b = finalDamage
    c = hpDamage
    d = dmgSrcType
    e = actionOrNull 指针
    f = attackerOrNull 指针
    g = timing
"""

import threading
import time
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from addons.WarpHook.warp_stub import WarpNamespace  # noqa: F401

ADDON_NAME = ADDON_ARG['AddonName']  # type: ignore  # noqa: F821
_NAMESPACES = ADDON_ARG.get('Namespaces')  # type: ignore  # noqa: F821
_W = cast("WarpNamespace", _NAMESPACES.space('warp') if _NAMESPACES is not None else None)

_STOP = threading.Event()
_EVENT_ID = 34


def _worker(host) -> None:
    """不断取事件并打印；只读，不回写游戏状态。"""
    while not _STOP.is_set():
        try:
            events = host.events()
        except Exception as e:
            print(f'[{ADDON_NAME}] 读取事件失败: {e}', flush=True)
            events = []
        for ev in events:
            if int(ev.get('id') or -1) != _EVENT_ID:
                continue
            print(
                f'[{ADDON_NAME}] take-hp-damage '
                f'unit={ev.get("a")} final={ev.get("b")} hp={ev.get("c")} '
                f'src={ev.get("d")} action=0x{int(ev.get("e") or 0):X} '
                f'attacker=0x{int(ev.get("f") or 0):X} timing={ev.get("g")}',
                flush=True,
            )
        _STOP.wait(0.5)


def _setup() -> None:
    """等宿主就绪后装观察钩，再起读取线程。"""
    if _W is None:
        print(f'[{ADDON_NAME}] WarpHook 命名空间不可用', flush=True)
        return
    game = _W.game
    if not game.wait_ready(120):
        print(f'[{ADDON_NAME}] 宿主未就绪，跳过观察', flush=True)
        return
    try:
        result = game.watch_take_hp_damage()
        print(f'[{ADDON_NAME}] 观察钩已装: {result}', flush=True)
    except Exception as e:
        print(f'[{ADDON_NAME}] 装观察钩失败: {e}', flush=True)
        return
    host = game.live().host()
    threading.Thread(target=_worker, args=(host,), daemon=True,
                     name=f'{ADDON_NAME}-worker').start()


if _W is not None:
    threading.Thread(target=_setup, daemon=True, name=f'{ADDON_NAME}-setup').start()


def on_unload(*unused) -> None:
    """插件卸载：停线程并撤掉观察钩。"""
    _STOP.set()
    try:
        if _W is not None:
            _W.game.clear_take_hp_damage()
    except Exception as e:
        print(f'[{ADDON_NAME}] 撤钩失败: {e}', flush=True)


disabled = deleted = on_unload

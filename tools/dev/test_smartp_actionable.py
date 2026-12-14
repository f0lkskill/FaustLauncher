# -*- coding: utf-8 -*-
"""SmartP「不可行动」判定的回归测试。

0.8.2 及以前只把死亡/混乱/恐慌当作不可行动，漏掉了玻璃窗 v2.2
battle_reader 里的 E.G.O 侵蚀、IsUncontrollable 和游戏自己的
BattleUnitModel.IsActionable。这里锁住快照、引擎载荷、写回三层的行为。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SMARTP = ROOT / 'addons' / 'SmartP'


def _load(name: str):
    sys.path.insert(0, str(SMARTP))
    spec = importlib.util.spec_from_file_location(
        f'smartp_{name}', SMARTP / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[f'smartp_{name}'] = module
    spec.loader.exec_module(module)
    return module


snapshot = _load('snapshot')
engine = _load('engine')
writeback = _load('writeback')


def _base(**overrides):
    unit = {
        'dead': False,
        'alive_on_field': 1,
        'staggered': False,
        'panic': False,
        'eroded_turn': 0,
        'eroded_or_panic': 0,
        'erosion': 0,
        'ego_erosion': 0,
        'uncontrollable': 0,
        'actionable': 1,
    }
    unit.update(overrides)
    return unit


def test_normal_unit_can_act():
    state = snapshot.derive_action_state(_base())
    assert state['can_act'] is True
    assert state['keywords'] == []


def test_eroded_unit_cannot_act():
    state = snapshot.derive_action_state(_base(ego_erosion=1))
    assert state['can_act'] is False
    assert state['eroded'] is True
    assert state['keywords'] == ['EgoCorrosion']


def test_uncontrollable_unit_cannot_act():
    state = snapshot.derive_action_state(_base(uncontrollable=1))
    assert state['can_act'] is False


def test_game_is_actionable_false_cannot_act():
    state = snapshot.derive_action_state(_base(actionable=0))
    assert state['can_act'] is False


def test_dead_wins_over_alive_flag():
    state = snapshot.derive_action_state(_base(dead=1, alive_on_field=1))
    assert state['alive'] is False
    assert state['can_act'] is False


def test_staggered_and_panic_still_block():
    assert snapshot.derive_action_state(_base(staggered=1))['can_act'] is False
    assert snapshot.derive_action_state(_base(panic=1))['can_act'] is False


def test_engine_payload_carries_can_act_and_corrosion_keyword():
    snap = {
        'round': 1,
        'state': {'abnormality': False},
        'units': [{
            'unit_id': 1,
            'instance_id': 11,
            'faction': 0,
            'hp': 10,
            'max_hp': 10,
            'mp': 0,
            'dead': False,
            'staggered': False,
            'panic': False,
            'can_act': False,
            'keywords': ['EgoCorrosion'],
            'buffs': [],
            'speed': 5,
        }],
        'slots': [],
        'skills': {},
    }
    payload = engine.build_payload(snap)
    assert payload['units'][0]['canAct'] is False
    assert payload['units'][0]['keywords'] == ['EgoCorrosion']


def test_writeback_owner_can_act_uses_new_flag_and_legacy_fallback():
    assert writeback.owner_can_act({'owner_can_act': False}) is False
    assert writeback.owner_can_act({'owner_can_act': True}) is True
    assert writeback.owner_can_act({
        'owner_dead': False,
        'owner_staggered': False,
        'owner_panic': False,
    }) is True
    assert writeback.owner_can_act({'owner_panic': True}) is False
    # 旧快照只有 dead/staggered/panic，没有 owner_can_act。
    assert writeback.owner_can_act({}) is True


if __name__ == '__main__':
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            try:
                fn()
                print(f'ok   {name}')
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f'FAIL {name}: {exc!r}')
    raise SystemExit(1 if failed else 0)

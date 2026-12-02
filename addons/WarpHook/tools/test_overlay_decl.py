"""外绘声明区离线自测：不注入游戏，只验证 Python 侧写入与事件回传。

使用独立映射名，避免碰到游戏正在使用的共享内存。
"""
import os
import pathlib
import sys

root = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))

from warphook import host as H  # noqa: E402

os.environ[H.HOST_MAP_ENV] = r'Local\WarpOverlaySelfTest'

h = H.Host('overlay-self-test')
map_block = h.block()
assert map_block is not None, '无法创建独立共享内存映射'

ov = H.HostOverlay.from_address(map_block.address + H.HOST_OVERLAY_OFFSET)
before = int(ov.request_seq)

ok = h.overlay_apply([
    {'id': 1, 'title': '镜头', 'x': 30, 'y': 40, 'w': 400, 'h': 500,
     'rows': [{'kind': 'text', 'text': '第一页'},
              {'kind': 'sep'},
              {'kind': 'check', 'id': 7, 'ival': 1, 'text': '锁定缩放'}]},
    {'id': 2, 'title': '其他', 'x': 30, 'y': 40, 'w': 400, 'h': 500,
     'rows': [{'kind': 'button', 'id': 9, 'text': '执行'}]},
])
assert ok
assert int(ov.request_seq) == before + 1, 'request_seq 未递增'
assert int(ov.panel_count) == 2
assert int(ov.version) == H.HOST_OVERLAY_VERSION

p0 = ov.panels[0]
assert int(p0.id) == 1
assert p0.title == '镜头'.encode('utf-8')
assert int(p0.row_count) == 3
assert int(ov.rows[int(p0.row_first)].kind) == H.HOST_OVERLAY_ROW_TEXT
assert int(ov.rows[int(p0.row_first) + 2].kind) == H.HOST_OVERLAY_ROW_CHECK
assert int(ov.rows[int(p0.row_first) + 2].id) == 7
assert int(ov.rows[int(p0.row_first) + 2].ival) == 1
assert ov.rows[int(p0.row_first) + 2].text == '锁定缩放'.encode('utf-8')

p1 = ov.panels[1]
assert int(p1.id) == 2 and int(p1.row_count) == 1
assert int(ov.rows[int(p1.row_first)].kind) == H.HOST_OVERLAY_ROW_BUTTON

assert h.overlay_poll_event() is None, '无事件时不应返回'

ov.event_panel = 1
ov.event_row = 7
ov.event_kind = 0
ov.event_value = 0
ov.event_seq = int(ov.event_seq) + 1
event = h.overlay_poll_event()
assert event is not None
assert (event['panel'], event['row'], event['kind'], event['value']) == (1, 7, 0, 0)
assert int(ov.event_ack) == int(ov.event_seq)
assert h.overlay_poll_event() is None, 'ack 后不应重复返回同一事件'

h.overlay_clear()
assert int(ov.panel_count) == 0

print('PASS overlay declaration: panels/rows write, event return, ack')

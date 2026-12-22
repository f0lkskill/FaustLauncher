"""外绘声明区离线自测：不注入游戏，只验证 Python 侧写入与事件回传。

使用独立映射名，避免碰到游戏正在使用的共享内存。覆盖单插件写入、
多插件按 owner 合并与隔离清理、增量接口以及按面板归属路由事件。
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
h.overlay_clear(owner='清理')
before = int(ov.request_seq)

OWNER_A = '镜头插件'
OWNER_B = '战斗插件'

ok = h.overlay_apply([
    {'id': 1, 'title': '镜头', 'x': 30, 'y': 40, 'w': 400, 'h': 500,
     'rows': [{'kind': 'text', 'text': '第一页'},
              {'kind': 'sep'},
              {'kind': 'check', 'id': 7, 'ival': 1, 'text': '锁定缩放'}]},
    {'id': 2, 'title': '其他', 'x': 30, 'y': 40, 'w': 400, 'h': 500,
     'rows': [{'kind': 'button', 'id': 9, 'text': '执行'}]},
], owner=OWNER_A)
assert ok
assert int(ov.request_seq) == before + 1, 'request_seq 未递增'
assert int(ov.panel_count) == 2
assert int(ov.version) == H.HOST_OVERLAY_VERSION

p0 = ov.panels[0]
assert int(p0.id) == 1, '共享区 panel id 应为全局槽号'
assert p0.title == '镜头'.encode('utf-8')
assert int(p0.row_count) == 3
assert int(ov.rows[int(p0.row_first)].kind) == H.HOST_OVERLAY_ROW_TEXT
assert int(ov.rows[int(p0.row_first) + 2].kind) == H.HOST_OVERLAY_ROW_CHECK
assert int(ov.rows[int(p0.row_first) + 2].id) == 7
assert int(ov.rows[int(p0.row_first) + 2].ival) == 1
assert ov.rows[int(p0.row_first) + 2].text == '锁定缩放'.encode('utf-8')
assert int(ov.owners[0].used) == 1
assert int(ov.owners[0].local_id) == 1
assert bytes(ov.owners[0].owner).split(b'\0', 1)[0].decode('utf-8') == OWNER_A

p1 = ov.panels[1]
assert int(p1.id) == 2 and int(p1.row_count) == 1
assert int(ov.rows[int(p1.row_first)].kind) == H.HOST_OVERLAY_ROW_BUTTON
assert int(ov.owners[1].local_id) == 2

# 第二个插件增量写入：不能覆盖第一个插件的面板。
ok = h.overlay_apply([
    {'id': 1, 'title': '战斗', 'x': 50, 'y': 60, 'w': 320, 'h': 420,
     'rows': [{'kind': 'check', 'id': 3, 'ival': 0, 'text': '显示血条'}]},
], owner=OWNER_B)
assert ok
assert int(ov.panel_count) == 3
assert ov.panels[0].title == '镜头'.encode('utf-8')
assert ov.panels[1].title == '其他'.encode('utf-8')
assert int(ov.panels[2].id) == 3
assert ov.panels[2].title == '战斗'.encode('utf-8')
assert int(ov.owners[2].local_id) == 1
assert bytes(ov.owners[2].owner).split(b'\0', 1)[0].decode('utf-8') == OWNER_B
assert int(ov.rows[int(ov.panels[2].row_first)].id) == 3

# 第一个插件重写自己的面板：替换后仍保留第二个插件的面板与行。
ok = h.overlay_apply([
    {'id': 1, 'title': '镜头新', 'x': 30, 'y': 40, 'w': 400, 'h': 500,
     'rows': [{'kind': 'text', 'text': '新版'}]},
], owner=OWNER_A)
assert ok
assert int(ov.panel_count) == 2
assert ov.panels[0].title == '镜头新'.encode('utf-8')
assert int(ov.panels[0].id) == 1
assert int(ov.owners[0].local_id) == 1
assert ov.panels[1].title == '战斗'.encode('utf-8')
assert int(ov.panels[1].id) == 2
assert int(ov.owners[1].local_id) == 1

assert h.overlay_poll_event(owner=OWNER_A) is None, '无事件时不应返回'
assert h.overlay_poll_event(owner=OWNER_B) is None, '无事件时不应返回'

# 事件属于第二个插件：第一个插件轮询不能取走，也不能写 ack。
ov.event_panel = 2
ov.event_row = 3
ov.event_kind = 0
ov.event_value = 1
ov.event_seq = int(ov.event_seq) + 1
seq_b = int(ov.event_seq)
assert h.overlay_poll_event(owner=OWNER_A) is None, '其他插件的事件不应被取走'
assert int(ov.event_ack) != seq_b, '非事件归属插件不应确认事件'
event = h.overlay_poll_event(owner=OWNER_B)
assert event is not None
assert (event['panel'], event['row'], event['kind'], event['value']) == (1, 3, 0, 1)
assert int(ov.event_ack) == seq_b
assert h.overlay_poll_event(owner=OWNER_B) is None, 'ack 后不应重复返回同一事件'

# 指向不存在面板的事件不应被误确认。
ov.event_panel = 99
ov.event_seq = int(ov.event_seq) + 1
assert h.overlay_poll_event(owner=OWNER_B) is None
assert int(ov.event_ack) != int(ov.event_seq)

# 增量接口：注册、更新、注销都只影响本插件的目标分页。
assert h.overlay_register({
    'id': 5, 'title': '附加页', 'x': 10, 'y': 20, 'w': 200, 'h': 300,
    'rows': [{'kind': 'button', 'id': 1, 'text': '按钮'}],
}, owner=OWNER_A)
assert int(ov.panel_count) == 3
assert ov.panels[1].title == '附加页'.encode('utf-8')
assert int(ov.owners[1].local_id) == 5
assert ov.panels[2].title == '战斗'.encode('utf-8')

assert h.overlay_update(5, owner=OWNER_A, title='附加页2',
                        rows=[{'kind': 'text', 'text': '更新'}])
assert ov.panels[1].title == '附加页2'.encode('utf-8')
assert int(ov.rows[int(ov.panels[1].row_first)].kind) == H.HOST_OVERLAY_ROW_TEXT
assert ov.panels[2].title == '战斗'.encode('utf-8')
assert not h.overlay_update(999, owner=OWNER_A, title='不存在')

assert h.overlay_unregister(5, owner=OWNER_A)
assert int(ov.panel_count) == 2
assert ov.panels[0].title == '镜头新'.encode('utf-8')
assert ov.panels[1].title == '战斗'.encode('utf-8')
assert not h.overlay_unregister(5, owner=OWNER_A)

# 清理只移除本插件面板。
assert h.overlay_clear(owner=OWNER_A)
assert int(ov.panel_count) == 1
assert ov.panels[0].title == '战斗'.encode('utf-8')
assert int(ov.owners[0].local_id) == 1
assert h.overlay_clear(owner=OWNER_B)
assert int(ov.panel_count) == 0

# 默认 owner 取自 Host 的调用方/构造名。
assert h.overlay_apply([{'id': 1, 'title': '默认', 'rows': []}])
assert bytes(ov.owners[0].owner).split(b'\0', 1)[0].decode('utf-8')
assert int(ov.owners[0].local_id) == 1
h.overlay_clear()

print('PASS overlay declaration: multi-owner merge, isolated clear, incremental API, event routing')

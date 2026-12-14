"""Steam 高级启动项合成与写入的回归测试。

只验证纯逻辑：``%command%`` 拼接、D3D11 追加/去重、已有参数继承、
与目标一致时不碰 Steam、非 ``%command%`` 的自定义内容不擅自清空。
真实写入（关 Steam → 写 vdf → 重启）不在这里执行。
"""
import sys
import os

root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, root)

from functions.base import steam_game_args as sga  # noqa: E402


class FakeManager:
    def __init__(self, args='', force=False):
        self.values = {sga.ARGS_KEY: args, sga.D3D11_KEY: force}
        self.saved = 0

    def get_setting(self, key):
        return self.values.get(key)

    def set_setting(self, key, value):
        self.values[key] = value
        return True

    def save_settings(self):
        self.saved += 1
        return True


def main():
    calls = []
    original_get = sga._slo.get_launch_options
    original_apply = sga._slo.apply_launch_options

    try:
        # --- 纯拼接 ---
        assert sga.build_launch_options('', False) == ''
        assert sga.build_launch_options('  ', False) == ''
        assert sga.build_launch_options('', True) == '%command% -force-d3d11'
        assert sga.build_launch_options('-nojoy  -high', True) == \
            '%command% -nojoy -high -force-d3d11'
        # 用户自己已经写了这个参数: 不重复追加
        assert sga.build_launch_options('-force-d3d11', True) == \
            '%command% -force-d3d11'
        assert sga.normalize_args(' a\t b\n c ') == 'a b c'

        # --- 已经一致: 不关 Steam、不写文件 ---
        sga._slo.get_launch_options = lambda: {
            "ok": True, "value": "%command% -force-d3d11"}
        sga._slo.apply_launch_options = lambda *a, **k: calls.append(k) or {
            "ok": True, "steps": [], "value": a[0] if a else ''}
        r = sga.sync_from_settings(FakeManager(args='', force=True))
        assert r['ok'] is True and r['changed'] is False, r
        assert not calls, '目标值一致时不应触发 Steam 重写'

        # --- 参数为空、没开 D3D11: 写空文本, 不留孤零零的 %command% ---
        sga._slo.get_launch_options = lambda: {
            "ok": True, "value": "%command% -old"}
        written = {}

        def _apply(value, **kwargs):
            written['value'] = value
            return {"ok": True, "steps": [
                {"step": "write", "ok": True, "detail": "已写入"}], "value": value}

        sga._slo.apply_launch_options = _apply
        r = sga.sync_from_settings(FakeManager(args='', force=False))
        assert r['ok'] is True and r['changed'] is True, r
        assert written['value'] == '', written

        # --- 参数为空、开着 D3D11: 只写 %command% -force-d3d11 (不继承旧参数) ---
        sga._slo.get_launch_options = lambda: {
            "ok": True, "value": "%command% -old"}
        written.clear()
        manager = FakeManager(args='', force=True)
        r = sga.sync_from_settings(manager)
        assert r['ok'] is True and r['changed'] is True, r
        assert written['value'] == '%command% -force-d3d11', written
        assert manager.values[sga.ARGS_KEY] == '', '设置项不应被旧 VDF 内容篡改'

        # --- 用户参数 + D3D11: 自己的参数在前, flag 追加在后 ---
        sga._slo.get_launch_options = lambda: {
            "ok": True, "value": "%command% -old"}
        written.clear()
        sga.sync_from_settings(FakeManager(args='-nojoy', force=True))
        assert written['value'] == '%command% -nojoy -force-d3d11', written

        # --- 只用用户参数: 关掉 D3D11 后不留下 flag ---
        sga._slo.get_launch_options = lambda: {
            "ok": True, "value": "%command% -existing -force-d3d11"}
        sga._slo.apply_launch_options = _apply
        written.clear()
        manager = FakeManager(args='-existing', force=False)
        r = sga.sync_from_settings(manager)
        assert r['ok'] is True and written['value'] == '%command% -existing', written

        # --- 参数与开关都空: 目标为空但 VDF 是别家自定义内容 -> 不清空 ---
        sga._slo.get_launch_options = lambda: {
            "ok": True, "value": '"D:\\Other\\Launcher.exe" --bind %command%'}
        written.clear()
        r = sga.sync_from_settings(FakeManager(args='', force=False))
        assert r['ok'] is True and r['changed'] is False, r
        assert not written, '非 %command% 的自定义启动项不应被替换'

        # --- 读不到 localconfig: 明确失败, 不猜着写 ---
        sga._slo.get_launch_options = lambda: {"ok": False, "value": ""}
        r = sga.sync_from_settings(FakeManager(args='-x', force=False))
        assert r['ok'] is False and r['error'], r

        print("Passed steam launch options: %command% format, empty stays empty, "
              "d3d11 append, skip unchanged, keep custom content")
    finally:
        sga._slo.get_launch_options = original_get
        sga._slo.apply_launch_options = original_apply


if __name__ == '__main__':
    main()

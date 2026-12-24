"""Compile-free protocol consistency check; does not import/inject WarpHook."""
import ast
import pathlib
import re

root = pathlib.Path(__file__).resolve().parents[1]
py_source = (root / 'warphook' / 'host.py').read_text(encoding='utf-8')
c_source = (root / 'src' / 'warp_layout.h').read_text(encoding='utf-8')
hook_source = (root / 'src' / 'warp_hook.c').read_text(encoding='utf-8')
action_source = (root / 'src' / 'warp_action.c').read_text(encoding='utf-8')
values = {}
for node in ast.parse(py_source).body:
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target = node.targets[0]
        if (isinstance(target, ast.Name) and
                target.id.startswith(('HOST_', 'CMD_'))):
            try:
                values[target.id] = eval(compile(ast.Expression(node.value), '', 'eval'), {'__builtins__': {}}, values)
            except (NameError, TypeError, AttributeError):
                pass
c_values = {}
for name, expr in re.findall(r'^#define\s+(WARP_\w+)\s+([^\n]+)', c_source, re.M):
    expr = expr.split('/*')[0].strip()
    if re.fullmatch(r'[A-Z_0-9\s()+*]+', expr):
        try:
            c_values[name] = eval(expr, {'__builtins__': {}}, c_values)
        except (NameError, SyntaxError):
            pass
for suffix in ('VERSION', 'EXPORT_COUNT', 'EXPORTS_OFFSET', 'EV_CTRL_OFFSET', 'EVENTS_OFFSET', 'READ_OFFSET', 'OBJECTS_OFFSET', 'CMD_BUF_OFFSET', 'THREAD_EXPORT_OFFSET'):
    assert values['HOST_' + suffix] == c_values['WARP_' + suffix], suffix
assert values['HOST_VERSION'] == 30
assert values['HOST_HOOK_SIZE'] == 344
assert values['HOST_MAX_TEXTS'] == 384
assert values['HOST_TEXTS_PRIMARY'] == 192
assert values['HOST_EXPORT_COUNT'] == 34
assert values['HOST_THREAD_EXPORT_OFFSET'] == 378256
assert values['HOST_OVERLAY_OFFSET'] == c_values['WARP_OVERLAY_OFFSET']
assert values['HOST_OVERLAY_OFFSET'] == 378320
assert values['HOST_OVERLAY_VERSION'] == c_values['WARP_OVERLAY_VERSION'] == 2
assert values['HOST_OVERLAY_OWNER_LEN'] == c_values['WARP_OVERLAY_OWNER_LEN'] == 48
assert values['HOST_OVERLAY_PANEL_OWNER_SIZE'] == 56
assert values['HOST_OVERLAY_SIZE'] == 23272
assert values['HOST_MAP_BYTES'] == 401592
assert re.search(r'^#define WARP_MAP_BYTES\s+\(WARP_OVERLAY_OFFSET \+ sizeof\(WARP_OVERLAY\)\)', c_source, re.M)
assert 'WARP_MAP_BYTES == 401592' in c_source
assert values['HOST_OVERLAY_MAX_PANELS'] == 8
assert values['HOST_OVERLAY_MAX_ROWS'] == 128
import json  # noqa: E402
addon_version = json.loads(
    (root / 'addon_info.json').read_text(encoding='utf-8'))['version']
version_match = re.search(
    r'^#define WARP_HOOK_VERSION_TEXT\s+"([^"]+)"', c_source, re.M)
assert version_match, 'WARP_HOOK_VERSION_TEXT 未定义'
assert version_match.group(1) == addon_version, '外绘标题版本与 addon_info.json 不一致'
assert re.search(r'^CMD_LIST_APPEND = 17\b', py_source, re.M)
assert re.search(r'^CMD_STATIC_SET = 18\b', py_source, re.M)
assert re.search(r'^CMD_LOAD_FIELD = 19\b', py_source, re.M)
assert re.search(r'^CMD_STATIC_SET_INT = 20\b', py_source, re.M)
assert re.search(r'^CMD_STATIC_SET_REF = 21\b', py_source, re.M)
assert c_values['WARP_CMD_LIST_APPEND'] == values['CMD_LIST_APPEND']
assert c_values['WARP_CMD_STATIC_SET'] == values['CMD_STATIC_SET']
assert c_values['WARP_CMD_LOAD_FIELD'] == values['CMD_LOAD_FIELD']
assert c_values['WARP_CMD_STATIC_SET_INT'] == values['CMD_STATIC_SET_INT']
assert c_values['WARP_CMD_STATIC_SET_REF'] == values['CMD_STATIC_SET_REF']
assert values['HOST_EXPORT_ORDER'][7] == 'il2cpp_thread_attach'
assert 'il2cpp_thread_detach' not in values['HOST_EXPORT_ORDER']
assert re.search(r'^#define WARP_HF_PATH_SCALE\s+0x800\b', c_source, re.M)
assert re.search(r'^#define WARP_HOOK_SIZE\s+344\b', c_source, re.M)
for counter in ('path_read_ok', 'path_read_fail',
                'path_write_ok', 'path_write_fail'):
    assert counter in c_source
    assert counter in hook_source
    assert counter in py_source
write_start = action_source.index('int warp_write_chain(')
write_end = action_source.index('/* 这条链是「遍历链」吗', write_start)
write_chain = action_source[write_start:write_end]
assert 'warp_can_write(p, 4)' in write_chain
scale_start = hook_source.index('v24d：按读链读出 float')
scale_end = hook_source.index('act_ = warp_on_event', scale_start)
assert 'g_hdr->vars[' not in hook_source[scale_start:scale_end]
hits_start = py_source.index('    def hits(')
hits_end = py_source.index('\n    def ', hits_start + 1)
assert 'self.block()' not in py_source[hits_start:hits_end]
print('PASS C/Python protocol v30: layout, safe field write, per-hook path stats, overlay owner area')

"""云端资源目录（addon_info / mod_info）的读取、分页与下载计数维护。

笔记第 0 页是头部（total_page、tags_style 等），后续每页是资源列表；
:class:`WebTrigger` 提供分页读取、全量拉取、按下载次数重排并写回，以及
把下载事件上报给用户系统。
"""

from functions.webFunc import Note
from functions.base.config.web_config import get_webnote
from functions.base.common.cloud_tags import normalize_tags_style
from json import loads, dumps

class WebTrigger:
    
    """云端资源目录与下载次数上报的封装，读写 addon_info/mod_info 两份笔记。"""
    def __init__(self):
        """按 web_config 里的地址创建两份云端笔记客户端。"""
        self.addon_info = Note("addon_info", get_webnote('addon_info')[0])
        self.mod_info = Note("mod_info", get_webnote('mod_info')[0])

    def _get_note_info(self, note:Note, allow_refresh=False):
        # 获取并载入笔记信息
        """读取并解析一份笔记 JSON；内容为空时返回空字典。"""
        note.fetch_note_info(allow_refresh)
        if not note.note_content.strip():
            return {}
        return loads(note.note_content)

    def get_note_info_mod(self, allow_refresh=False):
        """取 Mod 目录的原始笔记数据。"""
        return self._get_note_info(self.mod_info, allow_refresh)
    
    def get_note_info_addon(self, allow_refresh=False):
        """取插件目录的原始笔记数据。"""
        return self._get_note_info(self.addon_info, allow_refresh)

    def get_addon_info(self, page: int = 0, allow_refresh=False):
        """取插件目录的指定分页（第 0 页是头部）。"""
        return self._get_note_info(self.addon_info, allow_refresh)[page]

    def get_mod_info(self, page: int = 0, allow_refresh=False):
        """取 Mod 目录的指定分页（第 0 页是头部）。"""
        return self._get_note_info(self.mod_info, allow_refresh)[page]
    
    def _fetch_all(self, note, allow_refresh=False):
        """一次解析整个目录，避免分页间重复解析和刷新期间混用两个版本。"""
        data = self._get_note_info(note, allow_refresh=allow_refresh)
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            raise ValueError("暂时无法读取资源目录，请检查网络后重试。")

        # 第 0 页是头部信息，total_page 允许数字字符串或整数；
        # total_page 必须小于实际页数，否则说明云端分页还没同步完整。
        total = data[0].get("total_page")
        if isinstance(total, str) and total.isdigit():
            total = int(total)
        if type(total) is not int or total < 0 or total >= len(data):
            raise ValueError("资源目录分页不完整，请刷新后重试。")

        # 后续页面既可能是 {"items": [...]} 包装格式，也可能直接是资源列表。
        pages = []
        for page in data[1:total + 1]:
            items = page.get("items") if isinstance(page, dict) else page
            if not isinstance(items, list):
                raise ValueError("资源目录内容不完整，请刷新后重试。")
            pages.append(items)
        return pages

    def fetch_all_addon_info(self, allow_refresh=False) -> list:
        """取插件目录全部分页。"""
        return self._fetch_all(self.addon_info, allow_refresh)

    def fetch_all_mod_info(self, allow_refresh=False) -> list:
        """取 Mod 目录全部分页。"""
        return self._fetch_all(self.mod_info, allow_refresh)

    def _fetch_catalog(self, get_catalog, allow_refresh=False) -> dict:
        """读取目录头部和分页列表，保留 ``tags_style`` 等协议字段。"""
        data = get_catalog(allow_refresh=allow_refresh)
        if not isinstance(data, list) or not data:
            return {'pages': [], 'header': {}}
        header = dict(data[0]) if isinstance(data[0], dict) else {}
        if 'tags_style' in header:
            header['tags_style'] = normalize_tags_style(header.get('tags_style'))
        pages = [page for page in data[1:] if isinstance(page, list)]
        return {'pages': pages, 'header': header}

    def fetch_addon_catalog(self, allow_refresh=False) -> dict:
        """取插件目录的结构化数据 ``{'pages': [...], 'header': {...}}``。"""
        return self._fetch_catalog(self.get_note_info_addon, allow_refresh)

    def fetch_mod_catalog(self, allow_refresh=False) -> dict:
        """取 Mod 目录的结构化数据 ``{'pages': [...], 'header': {...}}``。"""
        return self._fetch_catalog(self.get_note_info_mod, allow_refresh)
    
    def add_download_number_addon(self, addon_name: str):
        """上报一次插件下载计数。"""
        self._report_download(addon_name, "addon")

    def add_download_number_mod(self, mod_name: str):
        """上报一次 Mod 下载计数。"""
        self._report_download(mod_name, "mod")

    @staticmethod
    def _report_download(name: str, kind: str) -> dict:
        """调用 user_api.report_download 上报下载次数，失败只打印。"""
        clean = str(name or "").strip()
        if not clean:
            return {"ok": False, "error": "名字为空"}
        try:
            from functions.base.player_core import user_api
            result = user_api.report_download(clean, kind)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, AttributeError) as exc:
            # 下载计数上报只是统计，失败只记录日志，不影响下载本身。
            print(f"[Cloud] 下载上报失败({kind}:{clean}): {type(exc).__name__}: {exc}")
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        
        if result.get("ok"):
            # 完成了下载 +1
            payload = result.get("data") if isinstance(result.get("data"), dict) else {}
            assert payload is not None
            print(f"[Cloud] {kind}「{clean}」下载次数 +1 → "
                  f"{payload.get('download_count')}")
        else:
            print(f"[Cloud] {kind}「{clean}」下载上报失败: {result.get('error')}")

        return result

    def sort_addon_info_by_download_number(self):
        """按 新发布/禁用/下载数 重排插件目录并写回云端。"""
        try:
            pages = self.get_note_info_addon()
            for page in pages[1:]:
                addons: list[dict] = page
                for addon in addons:
                    sorted(addon.keys(),reverse=True)
                addons.sort(key=lambda x: (
                    -x.get('is_new', False),
                    x.get('disabled', False),
                    -x.get('download_count', 0)
                ))
            self.addon_info.update_note_content(dumps(pages, indent=4, ensure_ascii=False))
            print("插件信息按下载次数排序完成")
        except Exception as e:
            print(f"排序插件信息时出错: {e}")

    def sort_mod_info_by_download_number(self):
        """按同样规则重排 Mod 目录，重新分 5 条一页并更新头部统计。"""
        try:
            pages = self.get_note_info_mod()
            old_header = dict(pages[0]) if pages and isinstance(pages[0], dict) else {}
            mods: list[dict] = []
            for page in pages[1:]:
                for m in page:
                    mods.append(m)
            mods.sort(key=lambda x: (
                -x.get('is_new', False),
                x.get('disabled', False),
                -x.get('download_count', 0)
            ))

            new_pages = []
            page_count = 0
            total_page = len(mods) // 5 + (1 if len(mods) % 5 != 0 else 0)
            for i in range(total_page):
                page_count += 1
                new_pages.append(mods[i * 5:(i + 1) * 5])

            old_header['total_page'] = page_count
            old_header['total_mods'] = len(mods)
            if 'tags_style' in old_header:
                old_header['tags_style'] = normalize_tags_style(old_header.get('tags_style'))
            new_pages.insert(0, old_header)

            self.mod_info.update_note_content(dumps(new_pages, indent=4, ensure_ascii=False))
            print("Mod信息按下载次数排序完成")
        except Exception as e:
            print(f"排序Mod信息时出错: {e}")
    
    def sort_info_by_download_number(self, mode: str = "all"):
        """按 mode(all/addon/mod) 执行排序，非法模式抛 ValueError。"""
        if mode == "all":
            self.sort_addon_info_by_download_number()
            self.sort_mod_info_by_download_number()
        elif mode == "addon":
            self.sort_addon_info_by_download_number()
        elif mode == "mod":
            self.sort_mod_info_by_download_number()
        else:
            raise ValueError(f"未知的排序模式: {mode}")

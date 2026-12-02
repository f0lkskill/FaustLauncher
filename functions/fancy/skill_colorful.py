"""fancy 子模块：<skill_colorful>（具体职责见函数文档）。"""

from functions.fancy.dialog_colorful import apply_color_gradient_custom, gradient_end_color
from functions.base.settings_manager import get_settings_manager
from functions.base.common.json_io import read_json, write_json

settings_manager = get_settings_manager()
skill_text_gradient_rate:float = settings_manager.get_setting("skill_text_gradient_rate") # type: ignore

def get_personality_skill_files(path = "",head_str = "") -> list:
    """获取personalityskill文件。"""
    files = []

    for id in range(1,13):
        str_id = ""
        if id < 10:
            str_id = "0"+str(id)
        else:str_id = str(id)

        files.append(f"{path}{head_str}personality-{str_id}.json")

    return files

def skill_color_process(gameLang: str):
    """skill颜色进程相关处理。"""
    import os
    from functions.web_update.translation_source import get_translation_dir_name
    package_files = get_personality_skill_files(gameLang, get_translation_dir_name() + "/Skills_")
    config_files = get_personality_skill_files("resources/siner_skill_info/")

    try:
        sin_color = read_json("resources/siner_skill_info/sin_color.json")
    except Exception as e:
        print(f"加载 sin_color.json 失败: {e}")
        return

    for pf in package_files:
        
        if not os.path.exists(pf):
            print(f"文件不存在: {pf}")
            continue
            
        cf_path = config_files[package_files.index(pf)]
        if not os.path.exists(cf_path):
            print(f"配置文件不存在: {cf_path}")
            continue

        try:
            pf_c = read_json(pf)

            cf_c = read_json(cf_path)

            if not isinstance(pf_c, dict) or not isinstance(pf_c.get("dataList"), list):
                print(f"  [Cosmetic] 跳过技能渐变色(空文件/结构不符): {os.path.basename(pf)}")
                continue

            for skill_content in pf_c["dataList"]:
                success = False

                for skill_info in cf_c:
                    if skill_info['id'] == skill_content['id']:
                        for signal_skill in skill_content['levelList']:
                            info_type = skill_info.get('type','未知')
                            info_color = sin_color.get(info_type,'ffffff')
                            # 未知类型原本映射成白色，整段看起来就是默认原色；
                            # 改用中性灰蓝保证渐变仍然可见。
                            if str(info_color).lower().lstrip('#') in ('ffffff', 'fff'):
                                info_color = '#94a3b8'

                            def count_length(text: str) -> float:
                                """统计length。"""
                                return sum(0.5 if ch.isascii() else 1 for ch in text)

                            def truncate_by_display_len(text: str, max_len: float, ellipsis: str = '') -> str:
                                """按显示宽度截断纯文本（不处理富文本标签）"""
                                count = 0
                                for i, ch in enumerate(text):
                                    step = 0.5 if ch.isascii() else 1
                                    if count + step > max_len:
                                        return text[:i] + ellipsis
                                    count += step
                                return text
                            
                            name = signal_skill['name'] # 此时必须是纯文本
                            out_flag = False
                            if count_length(name) > 11:
                                out_flag = True
                                name = truncate_by_display_len(name, 11, '')
                            # 着色放最后
                            # 起点用同色系的浅色而不是纯白：纯白就是游戏默认
                            # 文字色，用户会以为整段没有渐变；终点保留罪孽色。
                            signal_skill['name'] = apply_color_gradient_custom(
                                name, gradient_end_color(info_color), info_color,
                                skill_text_gradient_rate
                            ) + ('...' if out_flag else '') # 决定要不要单独补省略号

                            success = True
                        break
                    
                if not success:
                    import sys
                    print(f"技能 {skill_content['levelList'][0]['name']} 缺少对应的 config 信息，跳过...")
                    if '--debug' in sys.argv:
                        print(f"技能 {skill_content['levelList'][0]['name']} 缺少对应的 config 信息，请求用户输入...")
                        skill_info = {
                            "id": skill_content['id'],
                            "type": input(f"请输入技能 {skill_content['id']} 的罪孽类型："),
                            "desc": input(f"请输入技能 {skill_content['id']} 的描述：")
                        }
                        cf_c.append(skill_info)

                write_json(pf, pf_c, indent=2)
                write_json(cf_path, cf_c, indent=2)

        except Exception as e:
            print(f"处理文件 {pf} 时出错: {e}")

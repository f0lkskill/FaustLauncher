"""设置页面的 Tk 控件渲染与读写交互。"""

import tkinter as tk
from tkinter import ttk, filedialog, messagebox, colorchooser
from functions.base.config.settings_manager import get_settings_manager
from functions.base.ui.color_scheme import C, ThemeColors, border_color
from functions.base.ui.custom_notebook import CustomNotebook
from functions.base.ui.style_utils import apply_scrollbar_style, RoundedFrame, RoundedButton
from functions.base.ui.animation_utils import smooth_scroll

_TITLE_FONT = ('Microsoft YaHei UI', 12, 'bold')
_DESC_FONT = ('Microsoft YaHei UI', 9)
_CONTROL_FONT = ('Microsoft YaHei UI', 10)
_SMALL_FONT = ('Microsoft YaHei UI', 9)
_BUTTON_FONT = ('Microsoft YaHei UI', 9, 'bold')
_BIG_BUTTON_FONT = ('Microsoft YaHei UI', 11, 'bold')


def _after_setting_change(key, value):
    """设置项改动的副作用钩子（目前只有 Steam 启动项绑定）。

    绑定要关掉/拉起 Steam，耗时且会阻塞 UI，所以一律丢后台线程。
    """
    try:
        from functions.base.startup.launcher_mode import STEAM_BINDING_KEY
        if str(key) != str(STEAM_BINDING_KEY):
            return

        import threading
        from functions.base.steam import steam_binding
        from functions.base.config.settings_manager import get_settings_manager

        # 取设置总入口的生效值：该键已下线，旧界面即使传来 True 也按关闭处理。
        effective = get_settings_manager().get_setting(key)

        def worker():
            """工作线程相关处理。"""
            try:
                result = steam_binding.apply(bool(effective))
                if result.get("ok"):
                    print(f"[SteamBinding] {result.get('message') or '已同步 Steam 启动项'}")
                else:
                    print(f"[SteamBinding] 同步失败: {result.get('error')}")
            except Exception as exc:  # noqa: BLE001
                print(f"[SteamBinding] 同步异常: {exc}")

        threading.Thread(target=worker, daemon=True, name="steam-binding").start()
    except Exception as exc:  # noqa: BLE001
        print(f"[SteamBinding] 钩子异常: {exc}")


class SettingsPage:
    """设置页面。"""
    def __init__(self, parent_frame, bg_color, lighten_bg_color):
        """初始化对象状态。"""
        self.parent = parent_frame
        self.settings_manager = get_settings_manager()
        self.setting_widgets = {}
        self.bg_color = bg_color
        self.lighten_bg_color = lighten_bg_color
        self.theme = ThemeColors(bg_color)
        self._card_bg = self.theme.surface
        self._card_border = self.theme.card_border
        self._entry_bg = self.theme.entry_bg
        self._trough_color = self.theme.trough

        self._anim_states = {}
        self._canvas_list = []

        self._scrollbar_style = apply_scrollbar_style(
            'Settings.Vertical.TScrollbar', bg_color, C.ACCENT)

        self.create_widgets()
        self.auto_refresh()

    def create_widgets(self):
        """创建widgets。"""
        outer_frame = RoundedFrame(self.parent,
                                   bg=self.lighten_bg_color,
                                   border_color=border_color(self.lighten_bg_color),
                                   radius=8)
        outer_frame.pack(fill=tk.BOTH, expand=True, padx=20, pady=10)

        content_frame = tk.Frame(outer_frame.inner, bg=self.lighten_bg_color)
        content_frame.pack(fill=tk.BOTH, expand=True, padx=12, pady=12)

        self.notebook = CustomNotebook(content_frame, bg=self.bg_color, accent=C.ACCENT)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=2, pady=(0, 8))

        settings_by_page = self.group_settings_by_page()
        page_names = [name for name in settings_by_page if name != "云端"]
        if "云端" in settings_by_page:
            page_names.append("云端")
        for page_name in page_names:
            page_frame = tk.Frame(self.notebook, bg=self.bg_color)
            self.notebook.add(page_frame, text=page_name)
            self.create_scrollable_settings_area(page_frame, settings_by_page[page_name])

        button_frame = tk.Frame(content_frame, bg=self.lighten_bg_color)
        button_frame.pack(fill=tk.X, pady=(6, 0), padx=10)

        reset_all_btn = RoundedButton(button_frame, text="↺ 重置所有设置",
                                      command=self.reset_all_settings,
                                      width=180, height=36,
                                      bg=C.WARNING,
                                      hover_bg=C.WARNING_HOVER,
                                      font=_BIG_BUTTON_FONT,
                                      radius=7)
        reset_all_btn.pack(anchor=tk.CENTER, padx=10)

    def group_settings_by_page(self):
        """分组设置by页面相关处理。"""
        settings = self.settings_manager.get_all_settings()
        settings_by_page = {}
        for key, setting_info in settings.items():
            if setting_info.get('type') == 'UNABLE_TO_EDIT':
                continue
            page = setting_info.get('page', '通用')
            if page not in settings_by_page:
                settings_by_page[page] = []
            settings_by_page[page].append((key, setting_info))
        return settings_by_page

    def create_scrollable_settings_area(self, parent, settings_list):
        """创建scrollable设置area。"""
        canvas_holder = tk.Frame(parent, bg=self.lighten_bg_color)
        canvas_holder.pack(fill=tk.BOTH, expand=True)

        canvas = tk.Canvas(canvas_holder, bg=self.bg_color,
                           highlightthickness=1,
                           highlightbackground=border_color(self.bg_color),
                           bd=0)
        scrollbar = ttk.Scrollbar(canvas_holder, orient="vertical",
                                  command=canvas.yview,
                                  style='Settings.Vertical.TScrollbar')
        scrollable_frame = tk.Frame(canvas, bg=self.bg_color)

        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )

        def _sync_canvas_width(event):
            """内部同步canvas宽度。"""
            canvas.itemconfigure('scroll_window', width=event.width)
        canvas.bind('<Configure>', _sync_canvas_width)

        canvas.create_window((0, 0), window=scrollable_frame,
                             anchor="nw", tags='scroll_window')
        canvas.configure(yscrollcommand=scrollbar.set)

        self.create_settings_controls(scrollable_frame, settings_list)

        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        self._canvas_list.append(canvas)
        self._anim_states[id(canvas)] = {'target': 0.0, 'current': 0.0,
                                         'start': 0.0, 'step': 0, 'steps': 0,
                                         'anim_id': None}

        def _on_mousewheel(event):
            """内部响应mousewheel。"""
            smooth_scroll(self, canvas, event.delta, self._anim_states[id(canvas)])

        canvas.bind("<MouseWheel>", _on_mousewheel)
        scrollable_frame.bind("<MouseWheel>", _on_mousewheel)
        self._bind_mousewheel_recursive(scrollable_frame, _on_mousewheel)

    def _animate_scroll_step(self, canvas):
        """内部animatescrollstep相关处理。"""
        state = self._anim_states.get(id(canvas))
        if state is None or state['steps'] <= 0:
            return

        state['step'] += 1
        t = state['step'] / state['steps']
        eased = t * t * (3 - 2 * t) if t < 1 else 1.0

        target = state['target']
        start = state.get('start', state['current'])
        new_frac = start + (target - start) * eased
        new_frac = max(0.0, min(1.0, new_frac))

        try:
            canvas.yview_moveto(new_frac)
        except tk.TclError:
            return

        state['current'] = new_frac

        if state['step'] < state['steps'] and abs(target - new_frac) > 0.0008:
            state['anim_id'] = canvas.after(12,
                                            lambda c=canvas: self._animate_scroll_step(c))
        else:
            state['anim_id'] = None
            state['current'] = target

    def _bind_mousewheel_recursive(self, widget, handler):
        """内部绑定mousewheelrecursive。"""
        try:
            klass = widget.winfo_class()
            if klass not in ('TCombobox', 'TSpinbox'):
                widget.bind("<MouseWheel>", handler)
        except tk.TclError:
            pass
        for child in widget.winfo_children():
            self._bind_mousewheel_recursive(child, handler)

    def create_settings_controls(self, parent, settings_list):
        """创建设置controls。"""
        tk.Frame(parent, bg=self.bg_color, height=8).pack(fill=tk.X)

        for i, (key, setting_info) in enumerate(settings_list):
            setting_type = setting_info.get('type', 'UNABLE_TO_EDIT')
            if setting_type == 'UNABLE_TO_EDIT':
                continue

            card_frame = tk.Frame(parent, bg=self._card_bg,
                                  relief='flat', borderwidth=0,
                                  highlightthickness=1,
                                  highlightbackground=border_color(self._card_bg))
            card_frame.pack(fill=tk.X, padx=18, pady=6)

            setting_frame = tk.Frame(card_frame, bg=self._card_bg)
            setting_frame.pack(fill=tk.X, padx=16, pady=12)

            setting_name = setting_info.get('name', setting_info.get('description', key))
            title_label = tk.Label(setting_frame,
                                   text=setting_name,
                                   font=_TITLE_FONT,
                                   bg=self._card_bg, fg=C.TEXT_PRIMARY)
            title_label.pack(anchor=tk.W, pady=(0, 4))

            if 'description' in setting_info and setting_info['description'] != setting_name:
                desc_label = tk.Label(setting_frame,
                                      text=setting_info['description'],
                                      font=_DESC_FONT,
                                      bg=self._card_bg, fg=C.TEXT_SECONDARY,
                                      wraplength=600, justify=tk.LEFT)
                desc_label.pack(anchor=tk.W, pady=(0, 8))

            current_value = self.settings_manager.get_setting(key)

            if setting_type == 'boolean':
                self.create_boolean_control(setting_frame, key, setting_info, current_value)
            elif setting_type == 'string':
                self.create_string_control(setting_frame, key, setting_info, current_value)
            elif setting_type in ['integer', 'float']:
                self.create_numeric_control(setting_frame, key, setting_info, current_value)
            elif setting_type == 'color':
                self.create_color_control(setting_frame, key, setting_info, current_value)
            elif setting_type == 'combobox':
                self.create_combobox_control(setting_frame, key, setting_info, current_value)

            reset_btn = RoundedButton(setting_frame, text="↺ 重置",
                                      command=lambda k=key: self.reset_setting(k),
                                      width=70, height=26,
                                      bg=C.DANGER_HOVER,
                                      hover_bg=C.DANGER_DARK,
                                      font=_SMALL_FONT,
                                      radius=6)
            reset_btn.pack(anchor=tk.E, pady=(6, 0))

        tk.Frame(parent, bg=self.bg_color, height=10).pack(fill=tk.X)

    def create_combobox_control(self, parent, key, setting_info, current_value):
        """创建comboboxcontrol。"""
        control_frame = tk.Frame(parent, bg=self._card_bg)
        control_frame.pack(fill=tk.X, pady=4)

        options = setting_info.get('options', [])
        combobox = ttk.Combobox(control_frame,
                                values=options,
                                style='App.TCombobox',
                                font=_CONTROL_FONT,
                                state='readonly',
                                width=45)

        if isinstance(current_value, int) and 0 <= current_value < len(options):
            combobox.set(options[current_value])
        else:
            combobox.set(options[0] if options else "")

        combobox.bind('<<ComboboxSelected>>',
                      lambda e, k=key, cb=combobox, opts=options:
                          self.on_combobox_change(k, cb, opts))
        combobox.pack(fill=tk.X, expand=True)
        self.setting_widgets[key] = combobox

    def on_combobox_change(self, key, combobox, options):
        """响应comboboxchange。"""
        selected_text = combobox.get()
        selected_index = options.index(selected_text) if selected_text in options else 0
        self.settings_manager.set_setting(key, selected_index)

    def create_boolean_control(self, parent, key, setting_info, current_value):
        """创建booleancontrol。"""
        var = tk.BooleanVar(value=current_value)
        checkbox_text = "  启用该选项"

        control_frame = tk.Frame(parent, bg=self._card_bg)
        control_frame.pack(fill=tk.X, pady=4)

        checkbox = tk.Checkbutton(control_frame,
                                  text=checkbox_text,
                                  variable=var,
                                  command=lambda: self.on_boolean_change(key, var),
                                  font=_CONTROL_FONT,
                                  bg=self._card_bg, fg=C.TEXT_PRIMARY,
                                  selectcolor=C.ACCENT,
                                  activebackground=self._card_bg,
                                  activeforeground=C.TEXT_PRIMARY,
                                  cursor='hand2',
                                  highlightthickness=0, bd=0)
        checkbox.pack(anchor=tk.W)
        self.setting_widgets[key] = var

    def create_string_control(self, parent, key, setting_info, current_value):
        """创建stringcontrol。"""
        control_frame = tk.Frame(parent, bg=self._card_bg)
        control_frame.pack(fill=tk.X, pady=4)

        if key == 'game_path':
            entry = tk.Entry(control_frame,
                             font=_CONTROL_FONT,
                             width=45,
                             relief='flat',
                             bg=self._entry_bg,
                             fg=C.TEXT_PRIMARY,
                             insertbackground=C.TEXT_PRIMARY,
                             highlightthickness=1,
                             highlightbackground=self._card_border,
                             highlightcolor=C.ACCENT)
            entry.insert(0, current_value)
            entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))

            browse_btn = RoundedButton(control_frame, text="浏览",
                                       command=lambda: self.browse_game_path(entry),
                                       width=60, height=26,
                                       bg=C.ACCENT,
                                       hover_bg=C.LEGACY_BLUE_HOVER,
                                       font=_BUTTON_FONT,
                                       radius=6)
            browse_btn.pack(side=tk.RIGHT)
        else:
            entry = tk.Entry(control_frame,
                             font=_CONTROL_FONT,
                             relief='flat',
                             bg=self._entry_bg,
                             fg=C.TEXT_PRIMARY,
                             insertbackground=C.TEXT_PRIMARY,
                             highlightthickness=1,
                             highlightbackground=self._card_border,
                             highlightcolor=C.ACCENT)
            entry.insert(0, current_value)
            entry.pack(fill=tk.X, expand=True)
            entry.bind('<KeyRelease>', lambda e, k=key: self.on_string_change(k, entry))

        self.setting_widgets[key] = entry

    def create_numeric_control(self, parent, key, setting_info, current_value):
        """创建numericcontrol。"""
        control_frame = tk.Frame(parent, bg=self._card_bg)
        control_frame.pack(fill=tk.X, pady=4)

        min_val = setting_info.get('min', 0)
        max_val = setting_info.get('max', 100)
        step = setting_info.get('step', 1)
        is_int = setting_info.get('type') == 'integer'

        value_text = (f"当前值: {int(current_value)}" if is_int
                      else f"当前值: {current_value:.1f}")

        value_label = tk.Label(control_frame,
                               text=value_text,
                               font=_SMALL_FONT,
                               bg=self._card_bg, fg=C.TEXT_MUTED)
        value_label.pack(anchor=tk.W, pady=(0, 2))

        range_label = tk.Label(control_frame,
                               text=f"范围: {min_val} ~ {max_val}  (步长: {step})",
                               font=('Microsoft YaHei UI', 8),
                               bg=self._card_bg, fg=C.TEXT_MUTED)
        range_label.pack(anchor=tk.E, pady=(0, 2))

        scale = tk.Scale(control_frame,
                         from_=min_val, to=max_val,
                         resolution=step,
                         orient=tk.HORIZONTAL,
                         length=300,
                         showvalue=False,
                         command=lambda v, k=key, l=value_label, is_int=is_int:
                             self.on_scale_change(k, v, l, is_int),
                         bg=self._card_bg,
                         fg=C.TEXT_PRIMARY,
                         troughcolor=self._trough_color,
                         activebackground=C.ACCENT,
                         highlightthickness=1,
                         highlightbackground=self._card_border,
                         cursor='hand2',
                         bd=0)
        scale.set(current_value)
        scale.pack(fill=tk.X, expand=True)
        self.setting_widgets[key] = scale

    def create_color_control(self, parent, key, setting_info, current_value):
        """创建颜色control。"""
        control_frame = tk.Frame(parent, bg=self._card_bg)
        control_frame.pack(fill=tk.X, pady=4)

        color_frame = tk.Frame(control_frame, bg=current_value,
                               width=56, height=34,
                               relief='flat', borderwidth=0,
                               highlightthickness=1,
                               highlightbackground=self._card_border)
        color_frame.pack_propagate(False)
        color_frame.pack(side=tk.LEFT, padx=(0, 10))

        color_entry = tk.Entry(control_frame, font=_CONTROL_FONT, width=12,
                               relief='flat',
                               bg=self._entry_bg,
                               fg=C.TEXT_PRIMARY,
                               insertbackground=C.TEXT_PRIMARY,
                               highlightthickness=1,
                               highlightbackground=self._card_border,
                               highlightcolor=C.ACCENT)
        color_entry.insert(0, current_value)
        color_entry.pack(side=tk.LEFT, padx=(0, 8))
        color_entry.bind('<KeyRelease>',
                         lambda e, k=key, ce=color_entry, cf=color_frame:
                             self.on_color_entry_change(k, ce, cf))

        color_btn = RoundedButton(control_frame, text="选择颜色",
                                  command=lambda k=key, ce=color_entry, cf=color_frame:
                                      self.on_color_button_click(k, ce, cf),
                                  width=80, height=26,
                                  bg=C.ACCENT,
                                  hover_bg=C.LEGACY_BLUE_HOVER,
                                  font=_BUTTON_FONT,
                                  radius=6)
        color_btn.pack(side=tk.LEFT)

        self.setting_widgets[key] = color_entry

    def on_boolean_change(self, key, var):
        """响应booleanchange。"""
        self.settings_manager.set_setting(key, var.get())
        _after_setting_change(key, var.get())

    def on_string_change(self, key, entry):
        """响应stringchange。"""
        self.settings_manager.set_setting(key, entry.get())

    def on_scale_change(self, key, value, value_label, is_int=False):
        """响应scalechange。"""
        value = float(value)
        stored_value = int(value) if is_int else value
        self.settings_manager.set_setting(key, stored_value)
        value_label.config(text=f"当前值: {int(value)}" if is_int else f"当前值: {value:.1f}")

    def on_color_entry_change(self, key, entry, color_frame):
        """响应颜色条目change。"""
        color_value = entry.get().strip()
        if not color_value:
            return
        try:
            color_frame.config(bg=color_value)
            self.settings_manager.set_setting(key, color_value)
        except (tk.TclError, Exception):
            pass

    def on_color_button_click(self, key, entry, color_frame):
        """响应颜色按钮click。"""
        current_color = entry.get().strip() or '#ffffff'
        try:
            result = colorchooser.askcolor(initialcolor=current_color)
            color = result[1] if result else None
        except (tk.TclError, Exception):
            color = None
        if color:
            entry.delete(0, tk.END)
            entry.insert(0, color)
            color_frame.config(bg=color)
            self.settings_manager.set_setting(key, color)

    def browse_game_path(self, entry):
        """browse游戏路径相关处理。"""
        from functions.base.steam.steam_locator import resolve_game_dir, GAME_EXE
        path = filedialog.askopenfilename(
            title=f"选择边狱巴士主程序 ({GAME_EXE})",
            filetypes=[("边狱巴士主程序", GAME_EXE), ("可执行文件", "*.exe"),
                       ("所有文件", "*.*")])
        if not path:
            return
        game_dir = resolve_game_dir(path)
        if not game_dir:
            print(f"错误: 选择的路径下没有 {GAME_EXE}: {path}")
            messagebox.showerror("路径无效",
                                 f"选择的目录下没有 {GAME_EXE}:\n{path}\n\n"
                                 f"请重新选择游戏主程序。")
            return
        entry.delete(0, tk.END)
        entry.insert(0, game_dir)
        self.settings_manager.set_setting('game_path', game_dir)

    def reset_setting(self, key):
        """重置setting。"""
        setting_info = self.settings_manager.get_setting_info(key)
        setting_name = (setting_info.get('name', setting_info.get('description', key))
                        if setting_info else key)

        if self.settings_manager.reset_setting(key):
            self.save_all_settings()
            self.refresh_all_displays()
            messagebox.showinfo("成功", f"已重置设置项: {setting_name}")

    def reset_all_settings(self):
        """重置全部设置。"""
        if messagebox.askyesno("确认", "确定要重置所有设置为默认值吗？"):
            self.settings_manager.reset_all_settings()
            self.save_all_settings()
            self.refresh_all_displays()
            messagebox.showinfo("成功", "已重置所有设置")

    def save_all_settings(self):
        """保存全部设置。"""
        if self.settings_manager.save_settings():
            pass
        else:
            messagebox.showerror("错误", "保存设置失败")

    def refresh_setting_display(self, key):
        """刷新settingdisplay。"""
        current_value: str = self.settings_manager.get_setting(key) # type: ignore
        setting_info: dict = self.settings_manager.get_setting_info(key)  # type: ignore

        if key in self.setting_widgets:
            widget = self.setting_widgets[key]
            setting_type = setting_info.get('type', 'string')

            if setting_type == 'boolean':
                try:
                    widget.set(current_value)
                except (tk.TclError, AttributeError):
                    pass
            elif setting_type == 'string':
                if isinstance(widget, tk.Entry):
                    widget.delete(0, tk.END)
                    widget.insert(0, current_value)
            elif setting_type in ['integer', 'float']:
                try:
                    widget.set(current_value)
                except (tk.TclError, AttributeError):
                    pass
            elif setting_type == 'color':
                if isinstance(widget, tk.Entry):
                    widget.delete(0, tk.END)
                    widget.insert(0, current_value)
                    color_frame = widget.master.winfo_children()[0]
                    if hasattr(color_frame, 'config'):
                        try:
                            color_frame.config(bg=current_value) # type: ignore
                        except (tk.TclError, Exception):
                            pass
            elif setting_type == 'combobox':
                if isinstance(widget, ttk.Combobox):
                    options = setting_info.get('options', [])
                    if isinstance(current_value, int) and 0 <= current_value < len(options):
                        widget.set(options[current_value])
                    else:
                        widget.set(options[0] if options else "")

    def refresh_all_displays(self):
        """刷新全部displays。"""
        for key in self.settings_manager.get_all_settings():
            self.refresh_setting_display(key)

    def auto_refresh(self):
        """autorefresh相关处理。"""
        self.save_all_settings()
        self.parent.after(1000, self.auto_refresh)

def init_settings_page(parent_frame, bg_color: str, lighten_bg_color: str) -> SettingsPage:
    """初始化设置页面。"""
    return SettingsPage(parent_frame, bg_color, lighten_bg_color)

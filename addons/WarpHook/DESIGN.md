# WarpHook v2 设计：宿主化 + 配置驱动 + 线程自持

> 目标形态：依赖 WarpHook 的插件**一行 C 都不用写**，`scr.py` 只负责声明配置。
> 本文是实现前的设计稿，先说清楚为什么、怎么做、代价在哪。

---

## 1. 当前问题清单

| 编号 | 问题 | 证据 |
| --- | --- | --- |
| P1 | 游戏刚启动就闪退 | `Player.log` 第 6 行 `Crash!!!`，栈为 `auto_boom` → `BaseThreadInitThunk` |
| P2 | 每个插件都带一份 C 源码与 DLL | AutoBoom 486 / NoGacha 623 / BattleSnark 1483 行，公共部分占 77% / 82% / 32% |
| P3 | 插件 `scr.py` 仍有底层兼容 | 结构体布局、类型宽度、`assert sizeof(...)` 散落各插件 |
| P4 | 启动器一退出，插件行为退化 | NoGacha 的换词逻辑跑在 Python 轮询里，启动器死掉就只弹固定一句 |
| P5 | 加钩子要改 C、重编译、重新部署 | 用户自己无法扩展 |

## 2. P1 崩溃根因（必须先修，与架构改造同源）

`addons/AutoBoom/auto_boom.c` 的 `watcher_thread()`：

```c
if (GetModuleHandleW(L"GameAssembly.dll")) {
    if (g_cfg) g_cfg->ga_found = TRUE;
    try_install();          /* ← 这里从工作线程直接调 il2cpp */
}
```

`GetModuleHandleW` 非空只代表 **DLL 被映射**，不代表 il2cpp 运行时初始化完成。
`try_install()` 里虽然有 `if (!domain) return;`，但域指针可能已非空、程序集数组却还在填充中，
此时 `domain_get_assemblies` / `assembly_get_image` / `class_get_method_from_name` 会读到未完成状态的内存，
崩在 `auto_boom.dll` 自己的工作线程上 —— 与栈完全吻合（`BaseThreadInitThunk` 起点）。

**以前不崩的原因**：注入发生在游戏跑起来之后，watcher 抢跑时域早已就绪。
现在 `register_start` 把注入挂在 gamestart 上，游戏一启动就注入，抢跑成功。

**结论**：il2cpp 调用不能由「我自己的时间表」决定，必须由「游戏的就绪状态」决定。

## 3. 设计原则

1. **所有 il2cpp 调用只在游戏主线程**，且只在确认就绪之后。
2. **工作线程只碰 Win32 与共享内存**，永不调用 il2cpp。
3. **插件零 C**：行为原语由 WarpHook 的宿主 DLL 提供，插件用配置声明「何时做什么」。
4. **注入后自持**：启动器退出不影响已注入的行为，DLL 用内存快照继续跑。
5. **配置向后兼容**：`warp` 段缺失的插件按旧路径（自带 DLL）处理，不强制迁移。

## 4. 三层架构

```
┌──────────────────────────────────────────────────────────────┐
│ 插件层（纯 Python，~60 行）                                    │
│   addon_info.json: { "warp": { hooks, texts, rules, panel } } │
│   scr.py: 读设置 → 组装配置 → PLUGIN.push() → 注入 → 状态转发   │
└───────────────────────────┬──────────────────────────────────┘
                            │ 共享内存（Local\WarpHost_<插件名>）
┌───────────────────────────▼──────────────────────────────────┐
│ 宿主层 warp_host.dll（WarpHook 自带，唯一 C 代码）              │
│   ├─ Bootstrap：等就绪 → 解析导出映射 → 逐个装配钩子            │
│   ├─ HookTable：由配置生成的「类/方法/argc → 事件」表            │
│   ├─ RuleEngine：事件 → every/chance → 行为原语序列            │
│   ├─ Primitives：popup / panel / block / kill / counter        │
│   └─ Reporter：命中数、最后触发、健康状态回写共享内存            │
└───────────────────────────┬──────────────────────────────────┘
                            │ MinHook（游戏主线程回调）
┌───────────────────────────▼──────────────────────────────────┐
│ 游戏进程（GameAssembly / UnityPlayer）                         │
└──────────────────────────────────────────────────────────────┘
```

### 4.1 Bootstrap 就绪判定（修 P1 的核心）

```
阶段 0  等 GameAssembly.dll 被映射          （GetModuleHandleW，纯 Win32）
阶段 1  等 il2cpp_domain_get() 返回非空      （只调这一个函数，未初始化时返回 NULL，安全）
阶段 2  等 domain_get_assemblies 返回非空 且 count >= 8
阶段 3  等首个 assembly_get_image 返回非空
阶段 4  再过 N 毫秒稳定窗（默认 1500ms）后装配钩子
```

任何一步不满足就 `WaitForSingleObject(stop, 250)` 重来，**不重试解析、不提交任何状态改变**。
阶段 1~4 全部通过才 `MinHook` 挂钩；此前 `status` 一律是「等待游戏加载」。

补充保险：装配失败不会崩（全部判空），失败原因写入 `last_error`，由 Python 侧显示。

### 4.2 线程隔离（原 standalone 模式已移除）

- DLL 在 `DllMain` 里打开并**长期持有**共享内存句柄；启动器进程退出后，只要 DLL 还持着，
  `Local\` 命名映射就继续有效，最后一份配置留在内存里。
- 文案池、随机数、计数、计时器**全部下沉到 DLL**：Python 只负责一次性灌入文本，
  之后每次触发由 DLL 自己选一句。
- v29 起不再有 `standalone` 模式：DLL 不检测启动器心跳，也不把宿主切到只读。
  `WARP_HEADER.heartbeat` 仅作诊断；重新连上的启动器可以直接写入新钩子表。
- v30 外绘声明区 `WARP_OVERLAY` 尾部追加 `WARP_OVERLAY_PANEL_OWNER owners[8]`，
  记录每个面板槽的插件归属（`owner`）与插件内原始 `local_id`；Python 侧按 owner
  合并写入并把共享区 `panel.id` 写成全局槽号，DLL 渲染与事件回传无需改变，
  Python 读取事件时按归属过滤并还原 `local_id`。
- DLL 在头部写 `host_pid`（游戏进程 PID），Python 用它与当前游戏 PID 比较来判断宿主是否还活着。

## 5. 配置协议（`addon_info.json` 的 `warp` 段）

```json
"warp": {
  "host": "warp_host.dll",
  "hooks": [
    { "class": "BattleObjectManager", "method": "OnRoundStart_Prepare", "argc": 1, "event": "round" },
    { "class": "BattleObjectManager", "method": "OnRoundStart_Model_Before", "argc": 1, "event": "round" }
  ],
  "texts": ["记录完毕。你的每一个选择，都已被我归档。", "..."],
  "rules": [
    {
      "event": "round",
      "every": 3,
      "chance": 30,
      "dedupe_ms": 800,
      "do": [
        { "act": "panel", "text": "$random", "hold_ms": 9000 }
      ]
    }
  ],
  "panel": {
    "portrait": "yesod.rgba",
    "bubble": "bubble.rgba",
    "anchor": "bottom-left",
    "portrait_h": 560,
    "bubble_box": [340, 242],
    "bubble_pos": [224, 271],
    "font_size": [21, 19, 17, 16, 14],
    "text_color": [0.17, 0.12, 0.24, 1.0]
  }
}
```

### 5.1 行为原语

| act | 参数 | 语义 | 对应旧实现 |
| --- | --- | --- | --- |
| `popup` | `text`, `title` | 调 `GlobalGameManager.OpenGlobalPopup` 弹原版窗 | NoGacha |
| `panel` | `text`, `hold_ms` | 自建 Canvas：立绘 + 气泡 + 文字 | BattleSnark |
| `block` | `ret` | 拦下原方法（返回指定值），配合 `hooks.block = true` | NoGacha 拦截 |
| `kill` | `delay_ms` | 起独立线程 → Sleep → `TerminateProcess` | AutoBoom |
| `count` | `field` | 计数器自增（也可直接读 DLL 内部状态） | 通用 |
| `log` | `text` | 写 `warp.log` 的 `[host]` 行 | 通用 |

`$random` 在 `texts` 池里随机取一句，由 DLL 内部 xorshift32 完成。

### 5.2 钩子能力

- `event`：自定义事件名，多条规则可挂同一事件。
- `argc`：参数个数（`il2cpp_class_get_method_from_name` 按名字+参数个数匹配）。
- `block`：`true` 时拦截（挂 `void` 返回的方法无效，宿主会自动忽略并记日志）。
- 父类方法自动沿 `il2cpp_class_get_parent` 链查找；虚方法只挂声明处一份（与现在一致）。

## 6. 迁移映射

| 插件 | 现在 | 迁移后 |
| --- | --- | --- |
| AutoBoom | 486 行 C + 177 行 py | **0 行 C** + ~45 行 py；`warp.hooks` 挂 `GlobalGameManager::FixedUpdate`? → 改用 `BattleObjectManager::OnRoundStart_Prepare` + `delay` 原语 |
| NoGacha | 623 行 C + 246 行 py | **0 行 C** + ~50 行 py；`hooks` 挂 `GachaUIPresenter::OnGachaSelected` + `block: true` |
| BattleSnark | 1483 行 C + 399 行 py | **0 行 C** + ~70 行 py；`hooks` 挂两个回合方法 + `panel` 原语 |

WarpHook 自身：`warp_host.dll` 约 1200~1500 行 C（现成代码可复用 80%：`bind_il2cpp`、`find_class`、
`method_pointer`、`resolve_popup_methods`、`show_vanilla_popup`、整套 UI 构建栈）。
`scr.py` 从 982 行缩到 ~300 行（`Runtime` 只剩「发配置 / 注入 / 收状态」）。

**合计 C 代码 2592 行 → ~1400 行；插件侧 Python 822 行 → ~165 行。**

## 7. 分阶段落地

| 阶段 | 内容 | 可验证结果 |
| --- | --- | --- |
| S0 | 宿主 DLL 骨架 + Bootstrap 就绪判定 | 冷启动注入不再崩，状态能到「已挂钩」 |
| S1 | HookTable + RuleEngine + `popup` / `log` | NoGacha 用配置跑通 |
| S2 | `kill` + `block` + 线程隔离 | AutoBoom 用配置跑通 |
| S3 | `panel` + 资源加载 | BattleSnark 用配置跑通 |
| S4 | 删旧 C 源码，`scr.py` 收敛 | 三个插件目录只剩 py + json + 资源 |

每个阶段都保持「旧插件仍可跑」，不做一次性切换。

## 8. 风险与代价

| 风险 | 说明 | 对策 |
| --- | --- | --- |
| 规则引擎表达力不足 | 以后插件想要「看图说话」之类复杂逻辑 | `hooks` 之外预留 `on_event` 的 Python 回调（启动器在线时生效），DLL 只做离线兜底 |
| `warp_host.dll` 单点 | 一处崩，所有依赖插件一起崩 | 所有 il2cpp 调用判空 + 就绪门闩；装配失败只降级不崩 |
| 配置格式演进 | 加字段要兼容旧版 | `warp.version` 显式版本号，未知字段忽略 |
| 打包体积 | 一个 DLL 服务所有插件 | 约 100KB，远小于各插件各带一份 |
| 资源文件体积 | `yesod.rgba` 998KB、`bubble.rgba` 1.4MB | 已在插件目录，迁移时不动 |

## 9. 待拍板

1. `warp_host.dll` 是否放在 `addons/WarpHook/` 内、由 WarpHook 自己注入（推荐），
   还是由启动器统一注入？
2. AutoBoom 的「延迟 N 秒后弹窗」是否用 `FixedUpdate` 计帧实现，还是用独立线程 Sleep？
   （独立线程更符合你说的「不依赖主线程节奏」，但要保证弹窗仍在主线程）
3. 迁移期间是否需要保留旧 DLL 路径作为回退开关（`warp.host: "legacy"`）？

---

## 10. 落地结果（已实现）

S0–S2 已完成并验证，S3/S4 按用户要求保留 BattleSnark 的自建 UI 栈。

| 插件 | 迁移前 | 迁移后 | C 代码 |
| --- | --- | --- | --- |
| WarpHook | — | `scr.py` + `warp_host.c/.dll`（43520 字节） | 宿主本体 |
| AutoBoom | 486 行 C + 714 行 py | **177 行 py**，声明 1 条钩子 | **零** |
| NoGacha | 623 行 C + 580 行 py | **212 行 py**，声明 2 条钩子 | **零** |
| BattleSnark | 1483 行 C + 942 行 py | 保留自有 DLL（UI 栈扩展性证明） | 保留 |

协议（`warp_host.c` ↔ `scr.py` 的 `Host`）：

```
WARP_HEADER 432B   magic version enabled hooked status last_error heartbeat standalone(废弃)
                   evt_count hook_installed hook_total panel_step last_event fired
                   ga_found popup_ok boot_at(u64) dedupe_ms host_pid log_tail[48] vars[8]
                   cmd_seq cmd_ack cmd_type cmd_result cmd_text[256]   ← 命令槽
WARP_HOOK   288B×32 klass[48] method[48] argc event_id every chance actions flags
                   hold_ms delay_ms guard_index guard_value
                   probe_class[48] probe_method[48] probe_index probe_slot guard_var
                   text_base read_base read_count cache_arg cache_slot
                   hits blocked（运行时计数）
                   when ret_kind ret_slot ret_const（v15，旧版这里是 pad）
文案池      128B×256 随机挑一句弹出去（按插件分段，段尾空串当界标）
导出表      64B×15   标准名按固定顺序映射成混淆名（v3 起 + gchandle_new/free）
事件 ctrl   16B      head / tail / dropped / pad（环形队列游标）
事件队列    60B×2048 WARP_EVENT { id, hook, tick, a, b, …, l }（12 格）
读取链      80B×128  WARP_READ { arg, nsteps, kind, out, off[8], deref[8] }
对象槽      8B×32    cache 钩子与 P6 构造对象落指针的地方；[30]/[31] tick 共享槽
buff 关注   8B×32    fnv1a64(名字) 列表，0 哨兵 —— buff_mask 读法按它置位
                     （成就侧 watched_buff_names() 的位序，v5 新段）
代读链      80B×1    v7 追加：命令通道 CMD_READ 用的一条读链（MAP 最尾部）
总长        177104B（协议 version=7：v3 加 2 导出，v4 钩子表 16→32，
                     v5 尾部追加 buff 关注哈希表，v6 只改读链语义（字典步
                     6/7 + kind 9），布局不变；v7 读链 4→8 跳（48B→80B）、
                     尾部再追加一条代读链，前面所有偏移不变。Python 侧按
                     version≥7 校验宿主，旧 DLL 拒绝装配）
```

**v7 为什么要加宽读链**：能进容器之后，「遍历 → 单位 → 模型 → 状态 → 血量」
正好 4 跳，一步富余都没有；buff 名字那条要 6 跳（模型→buff详情→List→元素→
静态数据→名字串），4 跳根本进不去。加宽到 8 跳后，一条链能从头走到尾。

钩子表 → 行为的三段式表达力：

1. **探针**（`probe_*`）：调参数对象的 0 参 getter，把整数写进 `vars[]`。
   `probe_index = -1` 表示读 `self`（v15），给 `get_Faction` 这类读自身状态的方法用。
2. **参数门**（`guard_var` / `guard_value`）：命中就彻底放行，既不拦也不弹。
   NoGacha 用它实现「放行付费单抽」——探针读 `GachaPayment.GachaType` 到 `vars[0]`，
   `guard_var=0, guard_value=1` 时直接 `return 0`。
   置 `WARP_HF_GUARD_NEG`（v15）反转判定：**相等才继续**，其余放行——配合读
   `self` 的探针，「只对某个实例生效」就成了一句话。
3. **动作**（`actions`）：`ACT_POPUP` 弹原版窗、`ACT_KILL` 结束进程；`flags=HF_BLOCK`
   让原方法不执行，返回 `ret_const`（v15，默认 0）。`every` / `chance` / `delay_ms` /
   `dedupe_ms` / `HF_ONCE` 决定何时触发。

读取链（`reads=`）是第 1 条的通用版：探针只能「调一个 0 参 getter 拿 int」，
读取链能「从任意参数出发，按偏移跳最多 8 跳（v7 起；v6 是 4 跳），落点按
int/float/bool/ptr/obscured/sum/count/text 解释」，结果直接写进事件槽。
每跳的动作由 `deref` 位决定：

| `deref` 值 | 动作 |
| --- | --- |
| `0` / `false` | 只加偏移（读内嵌 struct 的字段） |
| `1` / `true`（没写时的默认） | 加偏移后解引用（字段存的是对象引用） |
| `2` / `'list'` | 把当前指针当 `List<T>`，取第 `off` 个**引用**元素 |
| `3` / `'array'` | 把当前指针当 `Array<T>`，取第 `off` 个**引用**元素 |
| `4` / `'list_val'` | 同 `list`，但元素按 4 字节**值**取（`List<int>`） |
| `5` / `'array_val'` | 同 `array`，但元素按 4 字节**值**取 |
| `6` / `'dict'` | 把当前指针当 `Dictionary<K,V>`，取第 k 个**活跃** entry 的 value（引用）。步字典写 `'dict': k` 或 `'dict': 'iter'`（遍历，见下） |
| `7` / `'dict_val'` | 同 `dict`，但 value 是 4 字节**值**类型（`Dictionary<int,int>`） |

链长为 **0** 是另一种意思：不往前走，把参数本身的值当结果。这专给「参数是
值类型」的钩子用 —— `IsNodeCleared(int main, int sub, int node)` 的三个参数
就躺在寄存器上，没有任何偏移可跟。

il2cpp 取字段只有「加偏移 / 先解引用」两种动作，所以前两种就够；中间四种是为了
**进容器** —— 管理器身上的单位列表是 `List<BattleUnitModel>`，不遍历就够不着单位。
`List<T>` 的布局固定（`_items` 在 +0x10、`_size` 在 +0x18），`Array` 的 `max_length`
在 +0x18、元素从 +0x20 起，所以按下标取元素不需要类型信息。引用容器取 8 字节
指针，值容器（`list_val`/`array_val`）取 4 字节值、取完这个值就是终点。

`Dictionary<K,V>`（v6 的 6/7 步）布局同样是固定的：+0x18 指向 entries **Array
对象**（entry 数据从 +0x20 起）、+0x20 是 count；**字段顺序与 .NET reference
source 不同**，il2cpp 是 count(+0x20) / freeList(+0x24) / freeCount(**+0x28**) /
version(+0x2C) —— `freeList` 初值 -1 表示无死坑。真机实测纠错记录：曾按
reference source 把 freeCount 读在 +0x2C，结果读出 version（13）而 count 只有
3，`count - freeCount` 变负数、`dict_count` 恒 0；entries 里 hashCode/key/value
却是完好的（三槽全活跃）。entry 形如
`{ hashCode@+0, next@+4, TKey@+8, TValue }`，`Remove` 不搬数组只把 hashCode 改负
挂进空闲链，所以要按 `hashCode < 0` **跳过死坑**，活跃数 = count − freeCount。
**两个真机踩过的边界**：①遍历范围只能用 `count`(+0x20)，**不能用 entries 数组
长度** —— 后者是容量（2 的幂、一般大于 count），富余槽 `hashCode=0 / value=0`，
当活跃单位读会把长度灌大（实测一局 `count=11` 而容量 17）；②「从未用过」的槽
`hashCode` 是 **0**，只有 `Remove` 留下的死坑才是 **-1**，别用 `<=0` 判死坑。
entry 尺寸和 value 偏移随 `K`/`V` 形状变（int→引用 是 24/16，int→int 是 16/12），
C 侧没有类型信息，这两个数由配置方从 dump.cs 算好写进步里（`'value_off'` /
`'stride'`，缺省 16 / 24）。`BattleObjectManager._allUnitDictionary`
（`Dictionary<int, BattleUnit>`）就在 +0x90 —— 拿全场单位从此不用再找 List。

**遍历链（v6）**：字典步的下标写 `'iter'`（或配 `iter: true`）时，一次钩子命中
不再只取第 k 个 —— C 侧先摸底数出活跃 value 个数 N，然后对第 0..N−1 个 value
逐轮装载、各自发一个事件（上限 `WARP_ITER_MAX=256`，防偏移写错灌爆事件环）。
普通读链的值每轮不变，只算一次。批去重用「轮 0 快照哈希 + 轮数」抽样比对
（只缓存一个 int），拦得住「字典没变但钩子挂在每帧方法上狂跳」的高频场景。
**批去重只在钩子带 `HF_DEDUPE`（`flags=0x04`，便捷 API 的 `dedupe=True`）时生效**：
这一位没开，引擎只做普通单值去重，遍历批每回合都会全量重投 —— 真机实测，连打
三个回合、字典内容完全不变时，开位只投第一批，没开位三批全出。这是行为边界，
不是 bug。
真机用例（`Dictionary<int, BattleUnit>`，value_off/stride 从 dump.cs 的
`Dictionary<int, BattleUnit>` entry 布局算出）：

```python
host.hook('BattleObjectManager', 'SomeBulkyMethod', argc=0, event=1,
          reads=[
              # 事件 a：全场活单位数（聚合，整批只算一次）
              {'arg': 0, 'out': 0, 'kind': 'dict_count', 'off': [0x90]},
              # 事件 b/c：第 0..N-1 个单位的 hp / instanceID，每轮各发一条事件
              {'arg': 0, 'out': 1, 'kind': 'int',
               'off': [{'dict': 'iter', 'off': 0x90, 'value_off': 16, 'stride': 24},
                       {'off': 0x148, 'deref': True}]},
          ],
          dedupe=True)   # 字典没变（哈希+人数一致）整批不投
```

落点里 `sum` / `count` 是**聚合读**：从当前指针（应当是 `List<int>`）一次求出
总和 / 个数，写给 `out` 槽 —— `RailwayDungeonHistoryDataByCollection::.ctor`
的 `clear_turns` 参数（List<int>，九参构造）一条配置求出铁路总回合。
`dict_count`（v6）是字典版：活跃 entry 数 = count(+0x20) − freeCount(**+0x28**)，
「场上还有几个活单位」一类信号一条配置读出，与 List 的 `count`（+0x18）偏移
不同、别混用。`text` 是**字符串读**：按 il2cpp string 布局（len@+0x10、UTF-16
data@+0x14）读出内容、取开头的数字（"86" → 86），UI 文本类的信号源就够用了。
`buff_mask` 是**唯一的 C 特化读法**（v5）：从战斗单位出发走
「单位→buff详情→List→模型→名字串」四跳（`off[0..3]` 是字段偏移参数包，
不走通用步循环），每个 buff 的名字做 fnv1a64 后比对共享内存尾部的关注
哈希表，命中就把对应位置 1，产出 32 位掩码。表空（没有成就看 buff）直接
放弃，零开销。

成就那十六种 `BWK_*` 读法全都是「参数形状 × 读路径 × 输出方式」的组合，
有了读取链和容器步，它们退化成十六行配置。

> 边界：读取链读不到**函数返回值**（值在 xmm0/eax）—— 那是 `ret_kind` 的活，
> 见下一节；**变长字符串全文**读不了，`text` 落点只取开头数字。另外**一行的
> getter 会被 AOT 内联**，内存里没有调用指令，钩子命中 0 —— 选钩子要看方法
> 体积，不是看名字好不好听。

### 返回值与 POST（`when` / `ret_kind` / `ret_slot`）

thunk 是 `void __fastcall` 的：原先调完原函数就把 RAX / XMM0 留给运气——
没人碰它们就透传回调用方，碰巧一直没崩。要**读**返回值就得按类型调用：

```python
host.hook('RailwayDungeonHistoryDataByCollection', 'GetTotalClearTurn',
          argc=0, event=1, ret_kind='int32', ret_slot=0,
          reads=[{'arg': 0, 'out': 1, 'off': [0x10]}],   # self._collectionId
          when=1)      # 返回值语义上就是「调完才有」，带 ret_kind 自动转 POST
host.hook('BattleUnitModel', 'GetTakeAttackDmgMultiplier',
          argc=4, ret_kind='float')      # 取了但不直出，仅保证寄存器写回
```

`ret_kind='int32'` 按整数取 RAX、`'float'` 按 XMM0 取（位模式进事件格）；
离开 thunk 前把值**写回寄存器**（int→eax、float→xmm0）——否则 thunk 里任何
后续 C 代码（发事件、fire 动作）都可能破坏 XMM0，调用方拿到的就是垃圾。
`when=1`（POST）的事件在原函数调用**之后**发：构造函数里「调用之后才填好」
的字段（`RailwayDungeonFormerSaveData::.ctor` 的 node id / turn）、受击后
扣过血的三围（damage 钩子），都必须 POST。

### 对象槽（`cache`）

读取链只能跟着**这一次命中的参数**走。有些东西不是这样用的：老链路里
`cache_self` / `cache_arg1` 那两个读法命中时**只把指针存下来**，采样线程隔几秒
再来读它的字段。钩子命中的那一刻和真正要读的那一刻之间隔着时间，链没处可挂。

对象槽就是给这种用法准备的：

```python
host.hook('SaveManager', 'OnStageClear', argc=0, cache=(0, 0))   # self → 槽 0
host.hook('SomeStage', 'Load', argc=1, cache=(1, 1))             # 第一个参数 → 槽 1
```

`cache=(参数位, 槽号)`，参数位 0 是 self。钩子命中时 DLL 把那个指针写进槽里，
不发事件。读侧两个入口：

- 读取链里把 `arg` 写成 `0x100 + 槽号` —— 从那个对象出发，走链的逻辑与普通读链
  一模一样，由 C 侧在下次命中时执行；
- `Host.object_ptr(slot)` 直接拿地址，`Host.read_object(slot, chain, kind)` 在
  Python 侧按同一条链读。

槽里只有裸指针，**没有引用计数**：两次读之间对象可能已经被回收，地址随时可能
失效。所以 Python 侧的 `read_chain` 每一步都先问 `VirtualQuery`
（`warphook.base.can_read`）—— Python 读非法地址是直接段错误，没有异常可捕获，
这个校验只能自己做。

### 多作者分段（共享内存写规则，v0.9.2 起）

共享内存段（`Local\WarpHost_Default`）是**多个插件进程共用的**：成就观测在
独立子进程，NoGacha 在主进程，两边都要 push 钩子。谁整表清写谁就吞掉别人——
v0.9.1 真机上成就 25 条钩子就是这样被 NoGacha 的 2 条清掉的。规则从此是
**按 owner 分段、各管各的**：

| 段 | 主段（owner 名含「成就/achievement」） | 辅段（其余） |
| --- | --- | --- |
| 钩子槽 | 0..26 | 27..127 |
| 读链 | 0..95 | 96..127 |
| 文案 | 0..191 | 192..255 |

每个作者 push 时只 memset、只写自己段；`header.enabled` 不再被别人的 push
关掉（关掉的插件把自己段清空即等于停）。判定是纯名字运算（`_is_primary_owner`），
两个进程对同一个 owner 名必然算出同一段，无需握手。

### tick 共享槽（objects[30]/[31]，battle_snark 专用）

battle_snark 的气泡淡出需要每帧驱动，但 `Update`/`LateUpdate` 在游戏类上
未必有重载、钩不上。v0.9.2 起走函数指针共享：battle_snark 把
`sk_ui_tick` 写进 `objects[31]`（`objects[30]` 放 magic `0x534B5431`，
"SKT1"），WarpHost 的命令泵每帧检查 magic 后代跑——主线程安全，钩子
装不装得上都不影响气泡生命周期。battle_snark 退出时只清 [31] 留 magic。

### 事件队列与背压

事件环 2048 格 × 60 字节（约 120 KB）。游标放在 `WARP_EV_CTRL` 的
`head / tail / dropped / pad` 四个 int 里：生产者只碰 `head`，消费者只碰 `tail`，
两边都不加锁（64 位对齐的 int 读写本身是原子的，槽内容在 head 前进之前就写完了）。

读侧跟不上时**不阻塞游戏**，直接把 `tail` 往前推、覆盖最旧的，同时
`dropped` 累加。这个数字会经 `host.events_lost` 暴露出来：

```python
host.events()               # 读一批，读的同时把 dropped 的增量并进 events_lost
host.events_lost            # 引擎侧累计丢了多少条（只增不减）
```

`WarpSource.stats()` 里的 `lost` 就是它。**丢掉的和「没发生」必须能区分** ——
否则成就那边会把「这条内存读晚了」当成「这件事没发生」，规则静默错判。

容量选取：2048 格在 `dedupe` 关掉的 60fps 钩子下能缓冲约 34 秒，开了 `dedupe`
（值不变不投递）后一般几小时都用不完。真要观察长期高频采样，用 `every=N` 降频
比继续扩环更划算 —— 环越大，`GetTickCount()` 取模命中同一槽的概率越低，但
Python 一次性要读的条数也越多，反而更容易把单次 `pump()` 拖长。

### 事件去重（`dedupe=True`）

`FixedUpdate` 这类每帧调用的方法一秒能命中 60 次，一小时就是二十万条事件，
环形队列（2048 格）也撑不了几分钟，消费者只能在垃圾里捞针。所以钩子可以带
`dedupe=True`：**DLL 每次命中照样跑读链，但读出来的值跟上次全一样就不入队**。

```python
host.hook('GlobalGameManager', 'FixedUpdate', argc=0, event=1,
          reads=[{'arg': 0, 'out': 0, 'kind': 'int', 'off': [0x64]}],
          dedupe=True)          # 场景没变就一条都不投
```

三条设计约束：

1. **只有配了 `reads=` 才有意义**。没读链时 `a/b/c` 装的是参数指针，每次都不一样，
   去重等于没做 —— DLL 里也就直接跳过判断。
2. **判断放在自增 `head` 之前**。先占槽位再判断的话，被吞掉那条会在环形队列里
   留个空洞（Python 读到一条 `id=0` 的空事件），所以必须先跑完读链。
3. **只吞事件，不吞动作**。`HF_BLOCK` 的拦截、`HF_ONCE` 的「已经打过」标记、
   命中计数（`reserved[0]`）全都不受去重影响 —— 去重管的是「要不要告诉 Python」，
   不是「要不要做事」。

「上次的值」存在 DLL 进程的静态内存（`g_last_vals[32][12]` + `g_last_valid[32]`，
v6 起遍历批模式把 `g_last_valid` 用到 2=批），
不进共享内存：布局少改一处就少一次两边对不上的机会，而且插件本来也不需要读它。

命令通道（P5）：除了「挂钩子等游戏自己触发」，py 还能主动命令游戏做事。
`Host.popup(text)` / `Host.kill_game()` 只是往命令槽写 `cmd_type` + `cmd_text` 并递增
`cmd_seq`，然后等 `cmd_ack` 追上；真正的执行发生在游戏主线程——泵点有两个：任何
用户钩子命中时顺带泵一次，以及宿主自己在 `GlobalGameManager::FixedUpdate` 上补的
一条内部钩子（用户钩子已占该地址时自动跳过）。所以 `host.popup("...")` 一行就能让
游戏弹窗，不用关心线程，也不用等战斗回合。

**代读（v7 新增，`CMD_READ = 7`）**：命令通道原先只会「做事」，不会「读数」——
插件想看一眼某个对象的字段，只能自己装钩子制造事件。v7 把读取链也搬进命令通道：
Python 把一条 `WARP_READ` 写到 MAP 尾部那段 `代读链`（`WARP_CMD_READ_OFFSET`），
连同对象槽号一起发命令，DLL 在游戏主线程上跑 `warp_read_chain`，把值写回
`vars[6]`、遍历链的活跃数写 `vars[7]`。于是 `host.read(slot, chain)` 变成一次
同步往返（真机 20–40 ms），不占钩子槽、不需要重装钩子表、随时能调。

为什么不干脆在 Python 里读指针？因为插件跑在启动器进程，游戏对象在另一个
进程里 —— 直接 `ReadProcessMemory` 要常驻一个句柄和一套读链实现，裸读则直接
段错误（0.9.8 真机踩过，exit 139）。代读让「读」回到游戏进程内，安全检查
（`warp_can_read`）也全在那边。

`warp_on_event()` 返回位掩码：bit0 = 拦原函数、bit1 = 执行动作，由 160 个独立
thunk 按 `argc`(0..9) 分派——形状是 `(self, a1..aN, MethodInfo*)`，il2cpp 的
隐藏 `MethodInfo*` 参数也照收照转（非泛型方法体一般不读它，但 `.ctor` 这类
九参构造不敢赌）。`GetTakeAttackDmgMultiplier(unit, action, coin, attacker,
isCritical, info)` 这类方法有 6 个参数，出手者（attacker）在第 4 个上，只转发
`a1..a3` 的话「谁打的我」永远读不到。读取链的 `arg` 也是 0..6（0=this，1..6=参数）。

崩溃修复（P1）：`warp_wait_ready()` 五阶段门闩，**不调用 `il2cpp_thread_attach`**；
工作线程只做只读元数据查询，一切 `new` 对象/弹窗都在主线程钩子回调里。
`ga_found` 语义：0 未就绪 / 1 DLL 已映射 / 2 域在加载程序集 / 3 完全就绪。

线程自持（P4）：`warp_host.dll` 自己持有共享内存句柄，启动器退出不影响弹窗与计时。
v29 起取消心跳超时后的 `standalone` 只读模式；宿主进程 PID 写在 `host_pid`，
由 Python 判断是否还连着当前游戏。

## 11. 命名空间契约（`ADDON_ARG['Namespaces']`）

一个插件提供的能力必须收在**自己的名字**之下，不能占用通用名字。否则根上就是
「谁先注册谁占坑」，整个生态只能存在一套 `il2cpp` / `inject`，第二个想提供同样
能力的插件只能覆盖别人。

WarpHook 注册的是 `warp` 一个顶级 space 加五个子分区：

```
warp              顶级，提供方 WarpHook，带 name / version / description
warp.il2cpp       导出名解析：resolve / names_table / export_mapped
warp.inject       找进程、等引擎、远程线程注入
warp.shm          共享内存：open / SharedMap / ensure_exports
warp.plugin       共享宿主：Host / Runtime / 常量
warp.log          日志：write
```

子分区同时支持两种取法（第二个是子 space 本身，不是别名）：

```python
NS = ADDON_ARG['Namespaces']
WARP = NS['warp']                 # 依赖方只拿 warp 这一层
WARP.il2cpp.resolve()             # 嵌套访问
NS['warp.plugin'].Host            # 扁平访问，等价
```

**依赖方不要写** `ADDON_ARG['Namespaces'].il2cpp` —— 那是把整个容器当自己的
命名空间用了。`NS.space('warp')` 在依赖库没装时返回 `None`，依赖方据此降级。

## 12. 多插件共存的身份规则

`Host` 是全进程单例（挂在启动器的 `AddonManager` 上，跨插件重载共享），因为它
对应唯一一块共享映射、唯一一份 `warp_host.dll`。因此**任何「属于谁」的判断都不能
用实例字段**，`self.addon_name` 只会是第一个创建者的名字。

| 场景 | 规则 |
| --- | --- |
| `Host(...)` 构造 | `addon_name` 是显式参数，直接作为 owner 登记进 `_owners` |
| 钩子 / 文案 | 按 owner 分区存储，`_layout()` 拼成总表时给每段打 `owner` 标 |
| 日志前缀 | `log(msg, owner=...)` 现算，不用实例上的 `log_prefix` |
| 状态 | `status(owner=...)` / `_own_hits(cfg, owner)`，命中数与 `hook_total` 都按 owner |
| 监视线程 | **每插件一条**（`_watch_threads[owner]`），共用一条会让第二个插件永远不播报 |
| 文案池 | 全局 256 条，按开启的插件数均分（还要留一个空串当段尾界标）；台词多的插件不会再被截成一两条 |
| 注入 | 先查心跳与 `ga_found`，宿主已在跑就只 `push` 配置，绝不重复 `LoadLibrary` |
| 托盘菜单 | `_act(owner, fn)` 显式带上身份，菜单回调里没有插件调用栈 |

线程里没有调用栈，`_current_owner()` 认不出是谁——所以 owner 必须在**入口**取一次，
再一路显式传下去。这条规则适用于以后新增的任何按插件区分的行为。


## 13. 代码结构（分文件）

### C 侧（`warp_host.dll`）

原来是一个 1241 行的 `warp_host.c`，按职责拆成 9 个 `.c` + 2 个 `.h`。
`static` 全部去掉（跨翻译单元需要），能揭示的只有 `WarpHostState` /
`WarpHostVersion` 两个导出，和拆之前完全一致。

| 文件 | 职责 |
| --- | --- |
| `warp_layout.h` | 协议层：`WARP_HEADER`(432B)、`WARP_HOOK`(288B)、15 个函数指针类型 |
| `warp_internal.h` | 内部契约：`WARP_IC` / `WARP_SLOT`、全部 `extern` 全局与函数原型 |
| `warp_state.c` | 全局状态、日志、状态码、随机数 |
| `warp_shm.c` | 打开 / 创建共享映射 |
| `warp_il2cpp.c` | 混淆导出名绑定、类与方法解析 |
| `warp_ready.c` | 引擎就绪门闩（等程序集、稳定期、域初始化） |
| `warp_popup.c` | 原版弹窗、杀进程 |
| `warp_action.c` | 挑台词、执行动作、参数探针、单次事件入口 |
| `warp_hook.c` | thunk 表装配 / 卸载钩子（thunk 本体由 `warp_thunks.inc` 生成） |
| `warp_cmd.c` | 命令泵 + 对象构造（`popup` / `kill_game` / `make` / `call` / `str` / `release`） |
| `warp_host.c` | 控制线程、`DllMain`（只剩入口） |

钩子 thunk 是「每种参数个数 × 每个槽」各一份的定长表（每个 thunk 把槽号硬编码
进函数体，preprocessor 算不上下标），体积大且机械，改由
`addons/WarpHook/tools/gen_thunks.py` 生成 `src/warp_thunks.inc`。**改了
`warp_layout.h` 的 `WARP_MAX_HOOKS` 必须先重跑它再编译**：

```bash
python addons/WarpHook/tools/gen_thunks.py
```

编译（`MH` 是 MinHook 目录）。**产物必须直接落在 `addons/WarpHook/WarpHost_<version>.dll`** ——
文件名里的版本来自 `addon_info.json`，`Host.dll_path()` 会优先找它：
``WarpHost_<version>.dll`` → 目录里版本最高的 ``WarpHost_*.dll`` → 旧安装的
``warp_host.dll``。编到 `test/` 再忘了拷，会让「源码已改、机器上跑的仍是旧 DLL」，
症状极难认。

推荐直接用自带脚本（MinHook 已在 `third_party/minhook`，不依赖项目根 `test/`）：

```powershell
powershell -File addons/WarpHook/tools/build_host.ps1 -O2
```

手动编译：

```bash
MH=addons/WarpHook/third_party/minhook
gcc -shared -O2 -Wall -s -static-libgcc -o addons/WarpHook/WarpHost_1.0.1.dll \
  addons/WarpHook/src/warp_*.c \
  "$MH/src/hook.c" "$MH/src/buffer.c" "$MH/src/trampoline.c" "$MH/src/hde/hde64.c" \
  -I addons/WarpHook/src -I "$MH/include" -I "$MH/src/hde"
```

编完立刻核对版本与体积（旧 DLL 没被换掉的话，游戏里 `hdr.version` 和新源码对不上）：

```bash
md5sum addons/WarpHook/WarpHost_1.0.1.dll   # 与刚编出来的产物一致
```

### 宿主 DLL 版本化协议

- **为什么带版本号**：Windows 对同一个路径的 DLL 再次 `LoadLibrary` 只会增加
  引用计数，不会重新读取磁盘文件。固定名 `warp_host.dll` 在游戏运行中更新后，
  游戏进程里仍然是旧映像，启动器却看到磁盘清单已是最新，形成「版本记录新、
  运行时旧」的错位。版本化文件名让新版本总能落盘，游戏重启后按新名字加载。
- **目录里保留几份**：正常只保留当前版本一份。`Host.inject_now()` 在注入前调用
  `_cleanup_old_dlls()` 删掉旧版本；删除失败（旧 DLL 仍被游戏加载）就留着，
  下次注入前再删，不阻塞本次流程。
- **注入前检查**：`loaded_modules(pid)` 枚举游戏进程模块。当前版本已加载 → 跳过；
  发现任意旧版 WarpHook 模块 → 拒绝注入第二份，日志提示关闭游戏，避免两个
  宿主同时写同一块共享内存。
- **协议不匹配**：Python 侧 `HOST_VERSION` 高于 DLL 的 `cfg.version` 时，
  `Host` 把本进程管理的钩子清空并拒绝写新配置，`push()` 返回明确原因。旧 DLL
  不会继续执行上次的 block 钩子并返回 0，游戏文本不会被清空。
- **启动器侧**：自动更新永久依赖前会枚举游戏进程模块；插件目录里的 DLL 正在
  使用就跳过本次更新，等游戏退出后的下一次启动再替换。这样不会出现整目录
  替换失败，也不会提前把版本记录改成新值。
- **打包**：发布包包含当前版本的 `WarpHost_<version>.dll`，不包含旧版本
  DLL。`warp_host.dll` 只作为旧安装的兼容回退，不再作为发布文件名。

### Python 侧（`warphook/` 包）

`scr.py` 从 2310 行缩到 40 行，只做三件事：把插件目录放进 `sys.path`、
把 `ADDON_ARG` 交给包、注册命名空间。实现按「一层只依赖下一层」拆开：

| 模块 | 行数 | 职责 |
| --- | --- | --- |
| `env.py` | 19 | 插件作用域：`ADDON_ARG` / `ADDON_NAME` / `ADDON_MANAGER` |
| `base.py` | 732 | Win32、共享内存、il2cpp 导出名解析、注入、读取链翻译 |
| `host.py` | 1310 | `Host`：钩子表与文案池的配置端、命令通道客户端、代读 `read()` |
| `fields.py` | 183 | 字段表：类名 + 字段名 → 读链（偏移只在这一处记） |
| `objects.py` | 198 | 对象门面：`units()` / `Unit` / `snapshot()` / `scene()` 一键读 |
| `game.py` | 243 | `Gacha` / `GachaBill`：抽卡语义层（`on_buy` 交 Python 决定，`watch_native` 整单交给 DLL 自弹） |
| `service.py` | 690 | `Runtime` / `Service`：等游戏、注入、心跳、状态播报 |
| `registry.py` | 171 | 组装 `warp` 命名空间、卸载收尾 |

**双轨**：底层原语（`hook(reads=...)` / `Host.read(slot, chain)` / 手拼链）
一直可用，`fields` / `objects` 只是把最常见的几件事做成一脚油门 —— 它们最终
都落到同一条 `_encode_read`，不存在「高层一套、底层另一套」的分叉。

**两条必须知道的规则**：

1. 包里的模块读不到 `exec` 那份 globals，所以 `scr.py` 必须先调
   `warphook.bind(...)`，包内一律用 `env.ADDON_NAME` 这类写法。
2. 插件重载时启动器会重新 `exec` `scr.py`，但 `warphook.*` 已在
   `sys.modules` 里 —— 不清掉的话子模块不会重新执行，模块级单例还是旧的。
   `scr.py` 开头那段 `for _stale in ...` 就是干这个的。

`_owner_of_caller()` / `_caller_dir()` 都改成了「沿调用栈往上找」而不是固定
几层，正是为了让拆包以后不管中间多套几层仍然认得出真正的调用方。

## 14. P6 对象构造（协议 v3，命令通道可编程化）

P5 之前命令通道只有两条硬编码命令（弹窗 / 杀进程）。P6 把「做」这条线
泛化：**插件可以构造对象、调用方法、造字符串**，全程游戏主线程执行、
插件侧零 C。

### 协议变更（v2 → v3）

- 导出表 13 → **15**：追加 `il2cpp_gchandle_new` / `il2cpp_gchandle_free`
  （构造出来的对象挂强句柄，防 GC 在使用前收走）。两个都缺也不致命，
  只是退化为裸指针落槽。`EV_CTRL` 起的全部偏移 +128 字节机械平移，
  映射总长 167936 → **168064**。
- `cmd_type` 从单命令编号变成**打包字**：
  `code | (argc<<8) | (retkind<<12) | (slot<<16)`，`code` 3=MAKE、4=CALL、
  5=STR、6=RELEASE。
- `vars[0..5]` 是参数（≤6 个），`vars[6]` 是返回值，`vars[7]` 是引用返回的
  输出槽号——这两个下标命令通道保留，配置探针 `probe_slot` 时要避开。
- 结果码：0 已执行 / 1 失败 / 2 未知命令 / 3 方法抛了异常 / 4 类没找到 /
  5 方法没找到 / 6 对象槽越界 / 7 参数超过 6 个。
- **静态调用约定**：`slot` 打包进一个字节，-1 会变成 255——所以 0xFF
  就是「静态调用（无 this）」的哨兵，Python 侧把 None 翻成 0xFF。

### C 侧原语（`warp_cmd.c`）

- 对象槽写入口统一走 `warp_slot_put(slot, obj, with_handle)`：写之前先解掉
  槽上旧句柄，`with_handle` 时 `gchandle_new(obj, strong=1)` 挂强句柄。
  `g_gc_handles[32]` 静态表记录槽→句柄映射。
- MAKE：`object_new` 分配 + （带参时）`.ctor` 经 `runtime_invoke` 执行。
  参数类型记在 `cmd_text` 的 `#` 后缀（`#iif` = int/int/float），缺省全按
  int；runtime_invoke 要的是「指向参数值的指针」，按类型搬进本地缓冲再取址。
- CALL：`cmd_text = "Ns.Klass::Method#kinds"`；this 取自对象槽（0xFF 走
  静态）；int32/float 返回从 box 对象 +0x10 解包写 `vars[6]`（对象头 8B +
  klass 8B）；引用返回直接落 `vars[7]` 指定的槽并挂句柄；方法抛异常走
  `runtime_invoke` 的 exc 出参 → 结果码 3。
- STR：`string_new` → 槽挂句柄。RELEASE：解句柄 + 清槽。

### Python API（`warphook/host.py`）

```python
slot = host.make('Sth.Klass', args=[1, 2.0], slot=20)     # 带参构造
host.call('Sth.Klass::DoIt', slot=slot, args=[('slot', 20)], ret='int32')
host.make_str('文本', slot=22)                            # 字符串也是对象
host.release(slot)                                        # 用完还回去
```

引用参数写 `('slot', n)`，打包时经对象槽解析成真实指针；`ret='ref'` 时
返回值落在 `out_slot`，拿到的是槽号。

### 线程纪律（不变的硬约束）

命令泵只在**游戏主线程**跑：泵点钩在 `GlobalGameManager::FixedUpdate`，
用户钩子命中时也顺路泵一次。命令通道共享内存是单向信箱：Python 写
`cmd_text/vars/cmd_type` 再递增 `cmd_seq`，C 先记 `cmd_ack` 再执行
（防弹窗重入重复执行），结果写 `cmd_result`，Python 轮询回读。

### 验证

`test/warp_cmd_smoke.py`：编一个带真桩的假 GameAssembly（导出名全用
原名，模块名必须是 `GameAssembly.dll`——宿主按模块名
`GetModuleHandleW` 绑定），MinHook 真挂一条钩子，测试自己调触发函数
驱动命令泵，26 项断言覆盖 MAKE（0 参 / 带参 #if）、CALL（实例 / 静态 /
int32 / float / ref）、STR、RELEASE（句柄分配与解放全程核对）、五个
错误码。布局常量直接 `import warphook.host`，永不漂移。

## 16. 对象门面与字段表（v7）

底层读完一个字段的完整姿势是：装钩子 → 拿对象槽 → 拼 4~8 跳的链 → 解析
事件。写一次行，写十次就想骂人。v7 把这件事拆成两层：

**`fields.py` —— 偏移只记一处**。类名 + 字段名翻译成读链，每条记录带
`verified` 标记（真机对过数没有）和 `note`（踩过的坑）::

    from warphook import fields
    fields.read_chain("BattleUnitModel", "_state", "_hp")
    # {'off': [{'off': 0x148, 'deref': True}, {'off': 0x148, 'deref': False}],
    #  'kind': 'obscured'}

**`objects.py` —— 一键读**，走命令通道代读，不占钩子槽::

    from warphook import objects

    bom = objects.bind_manager(host)          # 静态访问器抓单例
    for u in objects.units(host, bom):        # 全场单位
        print(u.instance_id(), u.hp(), "/", u.max_hp(),
              "理智", u.mp(), "速度", u.speed())
    objects.snapshot(host, bom)               # [{...}, {...}] 整场
    objects.scene(host)                       # {'scene': 1, 'time_scale': 1.0}

代价与边界要说清楚：

- **一次属性访问 = 一次代读往返**（真机 20–40 ms）。3 个单位 × 4 字段
  ≈ 0.5 s，做 1 Hz 采样够用；要「变化的一瞬间」还是得装 `reads=` 钩子。
- **对象槽是共享资源**：插件请用 24..29（0..23 主段留给成就观测）。
  29/30/31 是宿主保留位，见下条。
- **别钩 `GlobalGameManager.FixedUpdate` / `Update`**：那是命令泵自己的入口。
  插件也钩它，`warp_target_taken` 会让泵找不到落点，日志打
  `pump: no free entry point, cmd channel off`，`CMD_READ`（也就是
  `host.read`）全线失效。场景根对象宿主已经每帧缓存在**对象槽 29**，
  `objects.scene(host)` 直接读；`bind_scene()` 只等不钩。
  对象槽 **30/31** 是「每帧回调」保留位（`objects[30]=="SKT1"` 魔法值、
  `objects[31]`=回调函数指针，`warp_pump_ticks` 每帧代跑），写别的进去会让
  别人的 tick 静默失效。
- **`_allUnitDictionary` 只给 TValue**：`Dictionary<int, BattleUnit>` 的 key
  （阵营/序号）读不到，遍历只吐 value。要按阵营分就用 `_unitList`
  （`Dictionary<UNIT_FACTION, List<BattleUnit>>`），那是另一条键。
- **遍历范围只能用 `count`（+0x20）**，不是 entries 数组容量：容量是 2 的幂、
  通常大于 count，富余槽会被当成活跃单位；空槽的 hashCode 是 0，只有
  Remove 留下的死坑才是 -1。

### 16.1 字段表覆盖（v0.9.9 扩充）

`fields.FIELD_TABLE` 现在收录 **8 个类、62 个字段**，全部来自
`cache/hook/dump/E6312D92/out/dump.cs`（Il2CppDumper），抽取工具
`test/_dump_fields.py`（`--find 类名` 找行号，然后按行号抽字段表）：

| 类 | 字段数 | 说明 |
| --- | --- | --- |
| `BattleObjectManager` | 13 | 单例；字典/列表/回合死亡数 |
| `BattleUnit` | 3 | 字典 value 的壳，`_model` 在 +0x10 |
| `BattleUnitModel` | 37 | 单位本体：id/速度/位置/行动/情绪 |
| `CharacterState` | 26 | 血量理智生死，全是 `Obscured*` |
| `GlobalGameManager` | 13 | 场景/时间缩放/加载状态 |
| `BuffDetail` / `BuffModel` / `BuffStaticData` | 1/1/1 | buff 链三段 |

每条带 `verified`：`fields.verified_names("CharacterState")` 看哪些真机对过数，
`fields.unverified_names(cls)` 看哪些还是照 dump 抄的。**未验证的先用
`u.scan()` 打出来对一眼**，症状是 `None`（读不到）或者数很离谱。

`BattleUnitModel` 继承 `CombatUnitModel`，dump 给的是**绝对偏移**，所以
基类字段（`_instanceID@0x68` 这些）直接能用，不用管继承链。

### 16.2 一键扫描

```python
from warphook import objects

bom = objects.bind_manager(host, timeout=3)     # 静态访问器抓单例
u = objects.Unit(host, bom, 0)
u.scan()           # BattleUnitModel + CharacterState 全部 63 个字段
objects.scan_class(host, objects.SLOT_SCENE, "GlobalGameManager")   # 场景全字段
objects.scene_full(host)                                            # 同上，便捷版
```

`scan()` 是**摸底工具不是业务接口**：一个单位 63 个字段、每字段一次代读
往返，整场 11 个单位要 20 秒上下。真跑业务请只读关心的几个字段。

### 16.3 buff 的边界

纯命令通道那条路（8 跳用满）拿的是 buff **英文 ID** 的 32 位指纹：

```
BattleUnit → _model(+0x10) → _buffDetail(+0x100) → _grantedBuffList(+0x10)
          → [i] → _buffData(+0x68) → id(+0x18)   ← 正好 8 跳，用满
```

`kind='text'` 的落点是 `WARP_READ_TEXT_NUM`，它把 il2cpp string 换算成一个
数字（长度/哈希），**不是 UTF-16 原文**。

要原文，走 `access.reader()` 的跨进程读（0.9.9 已提供，不用等 v8）：

```python
b = u.buffs[0]
b.key      # "Breath"（BuffStaticData.id，插件判断用这个）
b.name     # "呼吸法"（BuffInfo._name，给人看）
b.icon     # "UnlockBuff_3" / None
b.type_id  # BUFF_UNIQUE_KEYWORD 枚举
b.stack, b.turn, b.max_stack, b.max_turn
u.buff("Breath")      # 英文 ID 或中文名都能查
u.has_buff("Breath")
```

实测（人格 10115，9 个 buff）：`BurningWoundYisangMask`(1/0)、
`BlessingOfIndexPrescriptAlly`(9/0)、`StackYisangSpecialSkill`(9/0)、
`Breath`(85/28)、`UnlockBuffAlly_3`(1/0)、`Shin_IndexFingerYisang`(1/0)、
`IndexPrescriptYi_3`(1/0)、`Protection`(1/0)、`Combustion`(3/1)。

> 中文名（`BuffInfo._name`）是**本地化显示值**，不同语言会变；跨版本判断
> buff 一律用 `key`。这条是踩过的：先按显示名做判断，换语言就全废。

## 17. 场景对象访问（门面层，v0.9.9 起）

### 17.1 三层，每层都能直接用

| 层 | 入口 | 什么时候用 |
| --- | --- | --- |
| 底层原语 | `host.hook()` / `host.read()` / `host.call()` | 要精确控制钩子、读链、静态调用 |
| 字段表 | `fields.read_chain("BattleUnit","_model","_state","_hp")` | 知道类名和字段名，自己拼链 |
| 门面 | `objects.access(host)` → `Unit` / `Buff` | 日常业务，一行拿到值 |

门面不藏底层：`Unit.read(...)` 还是「从这个对象出发自己拼链」，
`Unit.get_pro(...)` 是查字段表，`access.reader()` 给你跨进程读句柄。

### 17.2 一行读

```python
from warphook import game

acc = game.access(host)            # 自动保证 manager 已进对象槽（走静态访问器）
u = acc.get_obj(id=1)              # 按战斗内编号找；也可以 acc.units()[0]

u.id            # 1                 战斗内编号
u.identity      # 10115             人格 ID（原字段 _originID）
u.hp, u.max_hp  # 245, 248
u.sp            # 45                理智
u.speed         # 5.661
u.alive, u.is_panic, u.is_break, u.is_low_morale
u.hp_ratio      # 0.988

u.get_pro("origin_id")                     # 10215 —— 好记的名字，自动映射到 _originID
u.get_pro("CharacterState._maxHp")         # 248  —— 带类名前缀
u.get_pro("_isPanic")                      # False
u.props()                                  # 62 个字段的字典（摸底用，慢）
```

`get_pro` 支持三种 key：好记的别名（`origin_id`/`hp`/`sp`/`panic`…）、
dump 原名（`_originID`/`_hp`）、`类名.字段` 的点路径。

### 17.3 buff

```python
u.buffs                      # [Buff, ...]
for b in u.buffs:
    b.key                    # "Breath"  英文 ID（判断用这个）
    b.name                   # "呼吸法"  中文显示名（给人看，别用来判断）
    b.icon                   # "UnlockBuff_3" 或 None
    b.type_id                # BUFF_UNIQUE_KEYWORD 枚举
    b.stack                  # 85   强度/层数（界面上的大数字）
    b.turn                   # 28   剩余次数/回合
    b.max_stack, b.max_turn   # 99, 99
    b.stack_ratio            # 0.859
    b.raw()                  # 上面全部打包成 dict

u.buff("Breath").stack       # 按英文 ID 找
u.buff("呼吸法").stack        # 按中文名找
u.has_buff("Combustion")     # True/False
u.buff(0)                    # 按序号
```

`stack`/`turn` 走 `CMD_READ` 代读（`BuffInfo._stack@0x6C` / `_turn@0x70`）；
`key`/`name`/`icon` 是 il2cpp string，命令通道只回 32 位读不了，所以走一次
跨进程读（`access.reader()`，懒加载，读不到就返回 `None`，其余字段照常）。

**`key` 和 `name` 是两个不同字段**：`key` = `BuffStaticData.id@0x18`
（`"Breath"`），`name` = `BuffInfo._name@0x28`（`"呼吸法"`，本地化）。插件
里判断「有没有某个 buff」必须用 `key`。

### 17.4 ObscuredBool 的解码

`_isDead` / `_isPanic` / `_isBreak` / `_isLowMorale` 都是 `ObscuredBool`
（`byte key@0` + `int hidden@4`），真码 = `hidden ^ key`。C 侧 `kind='obscured'`
是按 `ObscuredInt`（int key）解的，对这几位会把 key 后面的字节也当 key，
读出来恒 181 —— 所以门面里分两次读、按 byte 解。

真机 11 个单位对照：假一律 `0xB5`，真 `0xD5`（`_isActivated` 全真）。
`objects.BOOL_FALSE = 0xB5`，其余算真。同一个单位 `id=28` 读出 `break=True`、
别的是 `False`，说明区分度是真实的。

### 17.5 边界

- **一次属性访问 = 一次 DLL 往返（20–40 ms）**。循环里读 11 个单位 × 6 个字段
  ≈ 1 秒。要「变化的一瞬间」用钩子，不要轮询。
- **对象槽**：24..28 可以自己用（门面默认 28），29 = 场景根（DLL 命令泵写），
  30/31 = tick 保留位。
- **字典只给 TValue**：`_allUnitDictionary` 是 `Dictionary<int, BattleUnit>`，
  遍历拿不到 key，想要 key 得按 `count` 逐 index 取。
- **遍历范围用 `count`（+0x20）**，不要用 entries 数组容量。

## 18. 音频：放一首 BGM（v0.9.10）

### 18.1 为什么不复用老插件的做法

老的 `BattleBGMExtend` 是自带 DLL 的插件：它钩住 30 多个音频方法
（`SoundManager.ChangeBGM`、`BattleSoundGenerator.StartBGM/StopAddedBGM`、
FMOD 原生 `EventInstance_Stop` 等），用自己的调用打 TLS 标记来豁免，
靠这套「互斥」把游戏自己的换曲锁住。

WarpHook 这边不需要那把锁 —— 我们只是想在战斗里换一首，不是要接管音频系统。
所以只留播放序列本身。

### 18.2 播放序列（照抄老插件的成功路径）

```
短名 = "event:/BGM/Battle/" 之后的部分
BattleSoundGenerator.StopBGM(0, 0)              // 停当前的
BattleSoundGenerator.StartAddBGM(短名, 1, 0)    // 播附加曲，STOP_MODE=1 立刻停
```

**`StartAddBGM` 收的是短名，不是完整 event 路径**。老代码里 `r->path + 18`
就是这个意思（`strlen("event:/BGM/Battle/") == 18`），传全长路径会静默不播。

`audio.play()` 里做的是：`make_str(短名, slot=27)` → `call(StopBGM)` →
`call(StartAddBGM, args=(('slot', 27), 1, 0))` → `release(27)`。
字符串必须先落进对象槽再用 `('slot', n)` 传 —— `call` 的 `p` 类参数只认指针。

### 18.3 接口

| 位置 | 签名 | 说明 |
| --- | --- | --- |
| `game` | `bgm(name, stop_current=True, wait=True, wait_timeout=120.0, timeout=2.0)` | 一行换曲，默认等宿主就绪 |
| `game` | `bgm_stop(restore=True, timeout=2.0)` | 停附加曲，`restore` 让游戏原曲回来 |
| `game` | `bgm_playing()` / `bgm_index()` | 状态查询 |
| `audio` | `play(host, name, ...)` / `stop(host, restore)` / `pause(host, value)` / `is_playing(host)` / `current_index(host)` | 自己拼序列时用 |
| `audio` | `full_path(name)` / `short_name(name)` | 补/截 `event:/BGM/Battle/` 前缀 |

`name` 两种写法都行：`'Battle_Cp9_Boss_10'` 或 `'event:/BGM/Battle/Battle_Cp9_Boss_10'`。

### 18.4 边界

- **只在战斗场景有意义**。主界面/剧情用的是另一套 BGM 系统，`StartAddBGM`
  是 `BattleSoundGenerator` 的静态方法。
- **游戏会自己把附加曲掐掉**。回合切换、战斗结束时游戏会调 `StopAddedBGM`
  / `StartBGM`。**0.9.27 起改用换曲锁**（`audio.guard_hook_defs` /
  `Battle.bgm_lock_install` / `Battle.bgm_lock`）：四条入口装成带
  `guard=(LOCK_SLOT, 1)` 的钩子，`bgm_lock(False)` 时游戏那四路调用被丢弃，
  FMOD 实例不中断、不重播。早期版本靠「每回合重放」硬扛，已废弃 —— 重放会让
  曲子从头起播，且和回合流程赛跑。锁只覆盖 4 条入口（辅段 5 格、门面回合钩子
  占 1 格），不宣称完整复刻旧插件的 `block_game`。
- **不预加载 bank**。`SoundManager.LoadBankFromLocal` 那套要求知道
  `StreamingAssets` 的绝对路径，WarpHook 不碰游戏文件。曲子都在游戏自带的
  战斗 BGM bank 里，不需要额外加载。
- **没有音量/淡入淡出控制**。要淡入得自己调 `SetParameterByName`，那属于
  「接管音频」，超出这层的范围。

## 19. 敌人生成 / 移除（v0.9.57）

### 19.1 为什么不直接调 CreateEnemyInStage

`BattleObjectManager.CreateEnemyInStage(GenerationData)` 会在内部创建
`BattleUnitView`、加载 Unity 资源。WarpHook 的 `CMD_CALL` 全部投递 worker
隔离舱，worker 线程碰 Unity 会直接把游戏崩掉（真机已复现）。所以生成/移除
一律只走**游戏自己的队列**：

```
生成  EnqueueCreateUnit(GenerationData)
移除  EnqueueRemoveUnitInstanceID(faction, instanceID, waveIndex)
```

真正的模型 / View / 生命周期由主线程在 wave 或回合时机处理。`immediate=True`
仍保留 `CreateEnemyInStage`，只用于诊断，不要在生产插件里开。

### 19.2 GenerationData 布局（64 字节）

| 偏移 | 字段 |
| --- | --- |
| 0x00 | id（EnemyStaticData / AbnormalityStaticData 编号） |
| 0x04 | level |
| 0x08 | syncLevel |
| 0x0C | waveIndex |
| 0x10 | firstTurnSpeed |
| 0x14 | faction（ENEMY=1） |
| 0x18 | position（MAIN=1 / SUB=2） |
| 0x1C | startPoint（Nullable<Vector3>，全 0 = null） |
| 0x30 | onCreatedUnit（Action，null） |
| 0x38 | isValid（置 1） |

正好一块命令缓冲 64 字节。`Host.write_buf(0, data)` 填好后用
`call(..., args=(('buf', 0),), via='invoke')` 传给 `EnqueueCreateUnit`。

### 19.3 移除用 GetModelList 找目标

`clear_enemies` 不按 identity 猜阵营，而是调
`BattleObjectManager.GetModelList(UNIT_FACTION, includeAssistance)` 拿
`List<BattleUnitModel>`，按 `_instanceID`（0x68）逐个入队移除。这样只删
指定阵营，玩家单位不会被误伤。List 和生成结果都临时占用对象槽 27
（`SLOT_SCRATCH`），同步命令结束即归还。

### 19.4 接口

| 位置 | 签名 | 说明 |
| --- | --- | --- |
| `game` | `create_enemy(id, level=-1, sync_level=-1, wave_index=0, first_turn_speed=0, position='main', immediate=False)` | 入队生成，下一回合出现 |
| `game` | `remove_enemy(instance_id, faction='enemy', wave_index=0)` | 单个入队移除 |
| `game` | `remove_enemies(instance_ids, faction='enemy', wave_index=0)` | 批量入队移除 |
| `game` | `clear_enemies(keep=(), faction='enemy', wave_index=0, include_assistance=False)` | 按阵营清空，保留 `keep` |
| `Host` | `write_buf(index, data)` / `put_slot(slot, ptr)` | 值类型缓冲 / 调试写槽 |

### 19.5 边界

- **只保证模型 + View**。`EnqueueCreateUnit` 不保证行动槽、pattern、AI 技能
  完整。嫉妒罪种这类 `BattleUnitModel_Abnormality` 尤其明显：`_sinActionList=0`、
  `_attackSkillList=0`、`PatternScript._patternList=0`，手动 `InitData` /
  `InitActionSlots` 也补不回来。完整初始化仍要依赖游戏自己的 wave 生成流程。
- **移除是延迟的**。`EnqueueRemoveUnitInstanceID` 只入队，下一回合或生成时机
  才真正移除。
- **不要用 `immediate=True`**。它在 worker 线程创建 View，会崩 Unity。
- **场景切换前清理自制单位**。空壳单位可能留下不完整的 View / DOTween，
  重进关卡清场景时有概率崩溃。

## 20. 主线程调用通道（v0.9.58）

### 20.1 为什么需要

`CMD_CALL` 全部投递 worker 隔离舱，普通读/音频没问题；但
`BattleObjectManager.CreateEnemyInStage` / `ForceCreateUnitsInQueue` 会在
内部创建 `BattleUnitView`、加载 Unity 资源，worker 线程直接调用会崩 Unity。
所以新增一条**主线程直接执行**的 CALL：

```
WARP_CMD_CALL_MAIN = 11
```

`warp_pump_commands` 收到它时不再 `work_submit`，而是直接调
`warp_cmd_call(...)`；Python 侧 `Host.call(..., main=True)` 发送这个命令码。

### 20.2 敌人生成走正常 wave 流程

```python
game.create_enemy(1110, level=47, sync_level=4)   # 默认 main=True
```

内部顺序（全部在主线程命令泵里）：

1. `EnqueueCreateUnit(GenerationData)`
2. `ForceCreateUnitsInQueue(ON_START_WAVE=0)`
3. `GetWaitingCreateUnitCount()` 确认队列已消费

这样 `CreateAllUnitinQueue(ON_START_WAVE)` 会走正常 wave 创建路径，
`OnAddUnit` / `PickSkills` 都执行，Abnormality 的 part 才会拿到
`currentSin/currentBattleAction`。

`immediate=True` 则主线程直接 `CreateEnemyInStage`，再补一次
`BattleUnitModel_Abnormality::PickSkills`；用于不想经过队列、需要立刻拿模型
句柄的场合。

### 20.3 level / syncLevel 必须给对

嫉妒罪种的技能列表来自 `AbnormalityStaticData.attributeList`（3 个
`UnitAttribute`），`AddSkillList` 会根据 `level/syncLevel` 过滤。传
`-1/-1` 时 `_skillList` 会缺技能（例如 `1040701,1040702,1040704`，缺
`1040703`），part 就不出招。正确值从当前关卡正常敌人读
`UnitDataModel._level` / `_syncLevel`（ObscuredInt 0xD0/0xE0）得到。

### 20.4 边界

- 主线程 AV **不会**被 worker 舱的 VEH 接住；`main=True` 只用于明确的
  Unity 调用，普通读链/音频仍走 worker。
- `main=False` 是旧的 worker 队列路径，只保证模型 + View，不保证
  `PickSkills`；仅用于排查。
- 协议升到 v16，旧 `warp_host.dll` 会被版本协商拒绝，必须重编译。

## 21. 敌人生成观察 / 改写（v0.9.59）

### 21.1 为什么不再自己造

自己 `EnqueueCreateUnit` 出来的 Abnormality 只保证模型 + View：`_skillList`
能补齐，但 part 的 `SinActionModel.currentSin` 依赖 `BattleActionModelManager`
的 `SetSinQueue/ReadyBattle` 和 wave 流程，手动 `PickSkills/OnAddUnit` 要么空转，
要么卡死主线程。所以改成**拦截游戏自己的生成入口，改它的参数**。

### 21.2 观察

两个入口都只读观察：

| 入口 | argc | 事件 | reads |
| --- | --- | --- | --- |
| `BattleObjectManager.CreateEnemyUnit` | 9 | 31 | a=id / b=level / c=syncLevel |
| `BattleObjectManager.CreateEnemyInStage` | 1 | 32 | a=GenerationData.id / b=level / c=syncLevel / d=faction |

`CreateEnemyInStage` 的参数是 struct，`reads` 用
`{'arg':1,'off':[0x0],'deref':[False],'kind':'int'}` 读 `GenerationData`
字段（id 0x0 / level 0x4 / syncLevel 0x8 / faction 0x14）。

### 21.3 改写

`Hook` 的 `rewrite=(1, slot)` 把 `CreateEnemyUnit` 的第 1 个参数换成对象槽
里的值。槽 31 放目标 id（`Host.put_slot(31, enemy_id)`），thunk 里
`a1` 变成该整数，原函数按新 id 创建。

槽 31 是 battle_snark 的保留位；观察/改写期间临时占用，不与其他插件并行
使用。Abnormality（嫉妒罪种）如果走 `CreateEnemyInStage`，这里的 int 改写
不生效，需要改 `GenerationData`（后续扩展）。

### 21.4 测试插件

`addons/EnemySpawnProbe`：加载后调用 `watch_enemy_spawn()`，轮询
`host.events()` 打印 31/32 事件，用来确认当前关卡里嫉妒罪种走哪个入口。

## 22. Abnormality part 替换（v0.9.62）

### 22.1 为什么不改生成 id

`10109` 是人格 id，`100101` 是 `AbnormalityPartStaticData` id，都不是敌人
本体 id。直接改 `CreateEnemyUnit` 的 id 会让 `EnemyStaticDataList.GetData`
返回 null，`CreateEnemyUnit` 抛 NRE，UI 崩坏（真机已复现）。

正确做法是保留正常生成 id，只替换 part 的静态数据。

### 22.2 写 List<int>

`List<int>` 布局：`_items` 对象指针在 0x10，Array 数据从 0x20 开始，
第 i 个元素地址 = `_items + 0x20 + i*4`。新增命令：

```
WARP_CMD_WRITE_LIST = 12
vars[0] = index, vars[1] = value, cmd_type[16..23] = List 对象槽
```

Python 侧 `Host.write_list_int(slot, index, value)`。纯内存写，worker 安全。

### 22.3 replace_abnormality_part

```python
game.replace_abnormality_part(100101, source_ids=range(1110, 1116))
```

内部：

1. `StaticDataManager.get_AbnormalityUnitList()`
2. 对每个 source id `AbnormalityStaticDataList.GetData(id)`
3. `get_AbnormalityPartIdList()` 拿 `List<int>` 对象槽
4. `write_list_int(list, 0, target_part_id)`

下一次游戏正常生成嫉妒罪种时，`CreateEnemyUnit` 会按新的 part id 创建
part，技能 / 行动槽 / `PickSkills` 全部走游戏自己的完整流程。

### 22.4 边界

- 只改静态数据；当前场上已经生成的敌人不会变，必须重进场景。
- `target_part_id` 必须存在于 `AbnormalityPartStaticDataList`，否则 part
  创建可能失败。
- `source_ids` 默认嫉妒罪种 1110..1115；其他关卡/敌人需要显式传。
- 协议升到 v17，旧 `warp_host.dll` 会被版本协商拒绝，必须重编译。

## 23. Abnormality 人格覆盖（v0.9.65）

### 23.1 part 表里没有正常人 personality 的 part

扫描 `AbnormalityPartStaticDataList` 的 1535 个 part：`104101`、`104001`、
`100101` 的 `attributeList` 都是空的，`10415` / `1041501` / `1001` 在
part 表里根本不存在。嫉妒罪种 111001 的 `attributeList` 是
`1040701/02/03`，所以 part 只是“本体 id*100+1”的部件数据，不是人格表。

正常人 personality 没有额外 part，不能靠替换 part 来模仿某个人格。

### 23.2 overridePersonalityId

`AbnormalityStaticData` 继承 `IncontrollableUnitStaticData`，本体上有：

```
overridePersonalityId // 0x1B0
```

1110 当前是 0（靠 part 111001 的技能）。把它写成目标人格 id（如 10415）
后，`UnitDataModel_Abnormality` 在正常创建时可从
`PersonalityStaticDataList` 按该人格加载技能/内容，不需要 part 替换。

### 23.3 WRITE_INT

协议 v18 新增：

```
WARP_CMD_WRITE_INT = 13
vars[0] = offset, vars[1] = value, cmd_type[16..23] = 对象槽
```

Python `Host.write_int(slot, offset, value)`，纯内存写，worker 安全（不碰
Unity 调用）。

### 23.4 接口与边界

```python
game.set_abnormality_personality(10415)  # 默认 1110..1115
```

- 只改静态数据；当前场上已生成的敌人不变，必须重进场景。
- 若目标人格不存在（`PersonalityStaticDataList.GetData` 返回 null），
  游戏创建时可能回退/报错，先用 `watch`/日志确认 id。
- 协议升到 v18，旧 DLL 会被版本协商拒绝，必须重编译。

### 23.5 槽逻辑：不要强制 false

override 后 Abnormality 需要玩家式槽逻辑才能选玩家技能/行动；强制
`IsSinSlotLogicSameAsPlayer=false` 会让敌人站着不出招（只保留空壳 View）。
正确做法是保留原逻辑，把 `GetMaxActionSlotNum` 限制为 1：既能继续出招，
又不会每回合结束加空槽、导致 `currentSelectSin` 为空。

### 23.6 场景门控

`SCENE_STATE` 枚举：

```
Login=0  Battle=1  Main=2  Story=3  Dungeon=4  MirrorDungeon=5
RailwayDungeon=6  StoryMirrorDungeon=7  ProjectGS=8  Rpg=9
```

等待/登录是 `0`，主界面是 `2`（不是 0）。`set_abnormality_personality`
在 `None/0/2` 时直接返回，不碰静态数据，避免等待界面里必然超时/命令通道忙。
真正需要写入时应在战斗、剧情或地牢场景（`1/3/4/5/6/7/8/9`）。

## 24. 关卡克隆与章节大关卡绑定（v0.9.70）

### 24.1 找到的结构

- 关卡表：`StaticDataManager.get_storyBattleStageList()` /
  `get_dungeonBattleStageList()` / `get_abBattleStageList()`；
  `StageStaticDataList.list` 0x10 才是可读的 `List<StageStaticData>`。
- **不要用 `StageStaticDataList.GetStage(id)`**：当前游戏版本返回字段
  错位对象（所有 id 都读到同一个错误指针 541758960）。
- 关卡字段：`id` 0x10、`_stageType` 0x20、`story` 0x60、
  `abnormalityEventList` 0x90、`stageScriptList` 0x98、
  `eventScriptName` 0xA0、`waveList` 0xB0。
- `Wave.unitList` 是 `List<EnemyData>`；`EnemyData` 字段
  `unitID` / `unitLevel` / `unitCount` / `unitSyncLevel`。

### 24.2 元素指针与克隆

协议 v19 新增两条 worker 命令：

```
WARP_CMD_LIST_ITEM = 14   # List<T> 元素指针 -> 对象槽
WARP_CMD_SET_ITEM  = 15   # 对象槽指针 -> List<T> 元素
```

`Host.list_item` / `Host.set_list_item` 对应实现；元素大小按 8 字节，
数组数据在 `+0x20`。流程是 `GetList()` → 遍历 List 找 id →
`list_item` 取源元素槽 → `MemberwiseClone` 到槽 30 → `set_list_item`
写回同 id 元素。`strip_story=True` 时把 `story`(0x60) 与
`eventScriptName`(0xA0) 的 8 字节指针清零。

### 24.3 章节大关卡类型

`PartStaticDataList.list` 0x10 → `PartStaticData` →
`subchapterUIList` 0x28 → `SubchapterUIDataInPart`：

- `SUBCHAPTER_TYPE.MAIN=0`：普通章节大关（12 条，100..110、9128）。
- `SUBCHAPTER_TYPE.SUB=1`：小节地图（9103..9127 等）。
- `SUBCHAPTER_TYPE.STAGE_NODE=3`：**直接进单场景的章节大关卡**，当前
  只有两条：
  - `subchapterId=9106, nodeId=910603` → `StageNodeInfo.stageId=10554`
  - `subchapterId=9108, nodeId=910803` → `StageNodeInfo.stageId=10557`
- 这里的 `nodeId` 是 UI 节点 id，不是 stage id。解析用
  `PartStaticDataList.GetStageInfoForUI(nodeId)`，返回的
  `StageNodeInfo.stageId` 才是关卡表 id；`nodeId` 字段在 0x10、
  `stageId` 在 0x1C、`_stageNodeType` 在 0x78。

### 24.4 点 UI 进编队/战斗

`game.stage_use(10554)` 把克隆写回 stage 10554 后，点现有
`STAGE_NODE` 章节大关卡 UI（9106/910603）即可走游戏原有的
`ChapterSelectionUIPanel` → 编队 → `EnterStage` 流程，不需要自己调
`EnterStageWithoutPartData`。

后续做“新 UI 条目”时，复用同一条链：克隆
`SubchapterUIDataInPart` + `SubChapterData` + `StageNodeInfo`，把 UI 的
`relatedData.nodeId` 指向新的 `StageNodeInfo.nodeId`，再让
`StageNodeInfo.stageId` 指向克隆的 `StageStaticData`；不要另写按钮，
否则会绕过编队/关卡校验。

### 24.5 边界

- 目前是浅拷贝：`waveList` / `stageScriptList` 与源关卡共享引用；
  后续改敌人的 Wave/EnemyData 需要深拷贝或替换列表。
- 等待/主界面（场景 0/2）不做静态数据写入；进入关卡场景后再操作。
- 协议 v19 的 DLL 替换后必须重开游戏，旧进程仍映射 v18。

## 25. 新增关卡与章节顶栏入口（v0.9.71）

### 25.1 LIST_INSERT

协议 v20 新增：

```
WARP_CMD_LIST_INSERT = 16
vars[0] = index, vars[1] = source_slot, cmd_type[16..23] = list_slot
```

C 侧直接操作 `List<T>`：`_items` 0x10、`_size` 0x18、`_version` 0x1C；
底层数组元素数据从 `+0x20` 开始，引用元素 8 字节。仅在
`_size < capacity`（数组长度在 `+0x18`）时插入，不自行分配新数组。

### 25.2 stage_add

`game.stage_add(source_id, new_id, enemy_ids=[...], level=45,
sync_level=1, count=1)`：

1. `MemberwiseClone` 素材 `StageStaticData` 到槽 30。
2. 写 `id`(0x10)、可选 `stageLevel`(0x14)/`recommendedLevel`(0x58)。
3. 遍历 `waveList` → `Wave.unitList` → `EnemyData`，写
   `unitID`(0x10)/`unitLevel`(0x14)/`unitCount`(0x18)/
   `unitSyncLevel`(0x1C)。
4. 清 `story`(0x60)、`eventScriptName`(0xA0)；
   `stageScriptList`(0x98)/`abnormalityEventList`(0x90) 的 List count
   置 0。
5. 用 `Host.list_append` 追加到关卡表，**不替换**源元素。

Abnormality 关卡的 wave 里要放 **AbnormalityStaticData id**（如嫉妒罪种
`1100`），不能放普通 EnemyUnit id（如 `90106/90107`），否则会生成
没有 pattern/action 的敌人壳。

### 25.3 chapter_add_top

`game.chapter_add_top(source_node_id=910803, new_node_id=910804,
stage_id=990001)`：

1. 扫 `PartStaticDataList.list` → `PartStaticData.subchapterUIList`，
   找 `_type==3` 且 `nodeId==source_node_id` 的 UI 数据。
2. `MemberwiseClone` `SubchapterUIDataInPart`，克隆 `relatedData`
   (`0x30`) 并把两边 `nodeId` 都改成新节点。
3. 扫所有 `SubChapterData.stageNodeList`(0x58) 找源节点，
   `MemberwiseClone` `StageNodeInfo`，写新 `nodeId`(0x10)/
   `stageId`(0x1C)/`_stageNodeType=0`(0x78)。
4. `list_insert(..., 0, ...)` 把节点和 UI 条目都插到列表顶部；原
   Walpu3 条目不动。

### 25.4 退出服务器失败

普通战斗退出走：

```
ExitStoryBattleCommand.Request(StageNormalReqResultFormat, callback)
  → HttpExitStageBattleCommand
  → ReqPacket_ExitStageBattle(stageid=...)
  → Server.PostWebRequest
```

`StageNormalReqResultFormat.stageid` 在 0x1C；自定义 id 服务器不认识，
所以退出报连接失败。可按以下顺序处理：

1. 最稳：退出请求只把 `stageid`（必要时同 chapter/subchapter/node）
   重写成素材关卡的合法 id，例如 `990001 -> 10557`，让服务器照常回包。
2. 只想 ban 掉这次请求：hook `ExitStoryBattleCommand.Request`，按
   当前自定义 stage id 设 guard，block 掉请求；必须同时处理 callback
   （否则战斗结果界面会等不到回调）。
3. 不建议直接 hook 全局 `Server.PostWebRequest`，那会把其他正常请求
   一起挡掉。

## 26. 自定义关卡服务器包旁路（v0.9.72）

协议 v21 给 `WARP_HOOK` 末尾增加：

```
guard_self_off   /* 288 按 self 字段值做条件 */
guard_self_value /* 292 */
write_self_off   /* 296 条件成立时写 self 字段 */
write_self_value /* 300 */
```

thunk 在 original 返回后检查 `*(int*)(self+guard_self_off)`，相等才写
`*(int*)(self+write_self_off)`。Python 用：

```python
host.hook('ReqPacket_EnterStageBattle', '.ctor', argc=6, when=1,
          field_guard=(0x1C, 990001), field_write=(0x1C, 10557))
host.hook('ReqPacket_ExitStageBattle', '.ctor', argc=1, when=1,
          field_guard=(0x1C, 990001), field_write=(0x1C, 10557))
```

`ReqPacket_EnterStageBattle.stageid` / `ReqPacket_ExitStageBattle.stageid`
都在 0x1C。只改自定义 id，普通关卡不匹配，其他服务器通信不受影响。
若服务器还校验 node/subchapter，需要再给这两个字段加同条件写；当前先按
stage id 验证。

入口/退出的完整门面：

```python
game.custom_stage_server_guard(990001, 10557)
```

## 27. 静态改写、字段链与动态扩容（v0.9.85）

游戏更新后，静态数据的入口对象和内部列表层级会变化。为了让插件只依赖当前
metadata 的偏移，而不必为每个字段增加一条固定协议命令，v24 追加了四条 worker
命令。它们在 `WARP_CMD_LIST_INSERT` 之后继续编号，共享映射原有布局不变。

### 27.1 STATIC_SET（18）

```text
cmd_text = "类名::字段名|class_init导出名|field_set导出名"
vars[0]  = 0 / 1
```

`warp_cmd_static_set` 沿最多 32 层基类查找字段，并记住声明该字段的类。写入前先
调用 `il2cpp_runtime_class_init(holder)`，再以单字节 `bool` 调用
`il2cpp_field_static_set_value`。当前仅承诺静态 `bool`；整数宽度、枚举底层类型
和引用字段需要各自专用的类型信息，不能把一字节写接口当成万能写入器。

导出名随命令文本传递，不扩充固定的 24 项导出表。Python 侧从当前混淆映射动态
解析 `il2cpp_runtime_class_init` 和 `il2cpp_field_static_set_value`。

### 27.2 LOAD_FIELD（19）

```text
cmd_text = "0x4A0,0x10,0x10"
cmd_type[16..23] = 起点对象槽
vars[7] = 输出对象槽
```

每一跳都把当前对象指定偏移处的 8 字节值当作下一跳对象。链最长 16 跳，只支持
引用字段；最终对象用强 GC 句柄写进输出槽。偏移解析使用 `strtoul`，坏地址仍由
worker 的异常隔离舱接住，但调用方仍应先确认起点对象有效。

### 27.3 LIST_APPEND（17）

```text
vars[0] = value 对象槽
cmd_type[16..23] = List 对象槽
cmd_text = 五个 il2cpp 导出名，以 | 分隔
```

元素类型从托管数组的类取得，待追加对象先经过
`il2cpp_class_is_assignable_from` 校验。容量足够时直接写尾部；容量不足时用
`il2cpp_array_new_specific` 按两倍容量分配，复制旧引用，再通过
`il2cpp_gc_wbarrier_set_field` 写回 `List._items`。成功后同时更新 `_size` 和
`_version`，让枚举器和依赖版本号的托管代码看见变化。

该接口只支持 8 字节引用元素。`List<int>`、结构体或其他值类型列表的元素步长
不是 8，必须走专用命令。新数组在复制期间挂强 GC 句柄；底层数组必须非空且容量
不小于 size，否则命令直接失败。

### 27.4 STATIC_SET_INT（20）

```text
cmd_text = "类名::字段名|class_init导出名|field_set导出名"
vars[0]  = int32 value
```

与 `STATIC_SET` 使用相同的基类字段查找和类初始化流程，但写入 4 字节
`int32`。`LimtoEntranceDials::UnlockCode` 这类整数静态字段必须走此接口；不要
用 `static_set` 的 1 字节写接口代替，否则会破坏相邻静态字段。

### 27.5 STATIC_SET_REF（21）

```text
cmd_text = "类名::字段名|class_init导出名|field_set导出名"
vars[0]  = 来源对象槽
```

与 `STATIC_SET_INT` 共享字段查找和类初始化流程，但写入一个 8 字节对象引用。
来源对象必须已在对象槽中；命令会拒绝空槽。它用于把运行时创建的组件挂回
`LimtoEntryScreen::_instance` 这类静态缓存，不复制对象，也不创建 GC 句柄。


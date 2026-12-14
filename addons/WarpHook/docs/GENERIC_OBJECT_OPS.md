# WarpHook 通用对象操作原语（v29 / 1.0.21）

## 边界

本层只提供**与具体游戏场景无关**的通用能力：

- 按“类名 + 字段名”解析实例字段，不写死偏移；
- 按名读取/写入实例字段原始 64 位值；
- 引用字段与值类型字段使用不同的写入方式；
- 类名支持 `命名空间.类名` 与嵌套类（`外层类.嵌套类`，如
  `SinManager.AutoTargetManager`）；短名兜底只在全局唯一时采用，撞名则拒绝解析；
- 不包含 battle / turn / skill / plan / smartp 等任何场景语义。

战斗快照、方案生成、方案校验、写回顺序、回滚等全部放在独立插件（如未来的 SmartP）里。

## 新增 il2cpp 导出

协议 v28 将导出表从 24 项扩到 32 项，新增：

- `il2cpp_field_get_offset`
- `il2cpp_field_get_name`
- `il2cpp_field_get_type`
- `il2cpp_field_get_value`
- `il2cpp_field_set_value`
- `il2cpp_class_get_fields`
- `il2cpp_object_get_class`
- `il2cpp_class_get_name`

共享内存布局随导出表扩大 512 字节（`WARP_MAP_BYTES = 401016`），协议版本 v28。

## 命令

| 命令 | 值 | 作用 |
| --- | --- | --- |
| `WARP_CMD_FIELD_OFFSET` | 27 | `"类名::字段名"` → `vars[6]` 字段偏移 |
| `WARP_CMD_FIELD_GET` | 28 | 对象槽 + 字段名 → `vars[6]` 低 32 位、`vars[7]` 高 32 位 |
| `WARP_CMD_FIELD_SET` | 29 | 对象槽 + 字段名；`vars[0]/[1]` 为 64 位值（值类型） |
| `WARP_CMD_FIELD_SET_REF` | 30 | 对象槽 + 字段名；`vars[0]/[1]` 为对象指针（引用类型） |
| `WARP_CMD_CONTAINER_LEN` | 31 | List / Array / Dictionary 长度 → `vars[6]` |
| `WARP_CMD_CONTAINER_GET` | 32 | List / Array 按下标取引用 → `out_slot` |
| `WARP_CMD_DICT_GET` | 33 | Dictionary 按字符串键取值 → `out_slot` |
| `WARP_CMD_BATCH` | 34 | 主线程批量执行通用对象操作（`batch.bin`） |
| `WARP_CMD_MAKE_ARRAY` | 35 | 按元素类名 + 长度创建托管数组 |
| `WARP_CMD_ARRAY_SET_REF` | 36 | 写数组引用元素（带 GC 写屏障） |
| `WARP_CMD_OBJECT_VALID` | 37 | 校验对象槽指针有效且类名（含基类）匹配 |
| `WARP_CMD_OBJECT_CLASS` | 38 | 读对象运行时类名 → `cmd_text` |
| `WARP_CMD_SAFE_FIELD_GET` | 39 | 原子：校验对象类名后读字段 |
| `WARP_CMD_SAFE_CONTAINER_LEN` | 40 | 原子：校验后读容器长度 |
| `WARP_CMD_SAFE_CONTAINER_GET` | 41 | 原子：校验后取容器元素 |
| `WARP_CMD_SAFE_DICT_GET` | 42 | 原子：校验后按 key 取字典值 |
| `WARP_CMD_SAFE_CALL_REF` | 43 | 原子：校验对象后主线程调用 0 参方法，引用返回落槽 |
| `WARP_CMD_RUN_ARENA` | 44 | 本地句柄 Arena：一次主线程执行，不写全局对象槽 |

字段查找沿基类链进行，最多 32 层。

## Python API

```python
host.field_offset("TextDataSet", "_uiList")          # -> 0x10
host.field_get_raw(obj_slot, "TextDataSet", "_uiList")
host.field_set_raw(obj_slot, "TextDataSet", "_someInt", value)
host.field_set_ref(obj_slot, "TextDataSet", "_uiList", ptr)
host.container_len(obj_slot)                       # List/Array/Dictionary
host.container_get(list_slot, 0, out_slot)         # List/Array 下标
host.dict_get(dict_slot, "key", out_slot)          # Dictionary<string,T>
host.run_batch([
    (host.BATCH_OP_FIELD_GET, 20, 1, 0, 0, "TextDataSet::_uiList"),
    (host.BATCH_OP_LOAD_OFFSET, 1, 0x10, 2, 0, ""),
    (host.BATCH_OP_DICT_GET, 2, 3, 24, 16, "mainui_main_button0"),
])
host.make_array("System.String", 2, 3)
host.array_set_ref(3, 0, string_slot)
host.object_valid(slot, "SinActionModel")     # 指针可读 + 类名/基类匹配
host.object_class(slot)                       # 运行时类名
host.safe_field_get(slot, "SinActionModel", "_unitModel")
host.safe_container_len(slot)
host.safe_container_get(list_slot, 0, out_slot)
host.safe_dict_get(dict_slot, "key", out_slot)
host.safe_call_ref("BattleUnitModel::GetSkillList", unit_slot,
                   "BattleUnitModel", out_slot)
host.run_arena([
    (host.ARENA_STATIC, 0, 0, 0, 0, "SinManager::_instance"),
    (host.ARENA_FIELD_GET, 0, 1, 0, 0,
     "SinManager::_sortingSinActionList"),
    (host.ARENA_CONTAINER_LEN, 1, 2, 0, 0, ""),
])
```

- `field_get_raw` 返回原始 64 位值：引用字段是对象指针，值类型是低 64 位；
- `field_set_raw` 用于值类型；
- `field_set_ref` 用于引用字段（`il2cpp_field_set_value` 对引用类型接收对象指针本身，而不是指向指针的缓冲区）。

## BATCH 指令

`batch.bin` 每条记录 268 字节：`u16 op / u16 flags / u32 a,b,c,d / char text[248]`。

## Arena 指令

`arena.bin` 使用同一记录布局，但句柄只存在于本次命令的本地表（0..63），执行结果写 `arena_result.bin`。

| op | 名称 | 参数 |
| --- | --- | --- |
| 1 | `ARENA_STATIC` | `b=out`，`text=类名::静态字段` |
| 2 | `ARENA_FIELD_GET` | `a=对象句柄`，`b=out`，`text=类名::字段名` |
| 3 | `ARENA_CONTAINER_LEN` | `a=容器句柄`，`b=out` |
| 4 | `ARENA_CONTAINER_GET` | `a=容器句柄`，`b=index`，`c=out` |
| 5 | `ARENA_DICT_GET` | `a=字典句柄`，`b=out`，`c=stride`，`d=value_off`，`text=key` |
| 6 | `ARENA_CALL_REF` | `a=对象句柄`，`b=out`，`text=期望类|类::方法` |
| 7 | `ARENA_OBJECT_VALID` | `a=对象句柄`，`b=out`，`text=期望类` |
| 8 | `ARENA_LOAD_OFFSET` | `a=对象句柄`，`b=偏移`，`c=out` |
| 9 | `ARENA_CALL_INT` | `a=对象句柄`，`b=out`，`text=期望类|类::方法`（返回值类型） |
| 10 | `ARENA_DICT_ITER` | `a=字典句柄`，`b=nth`，`c=out_key`，`d=out_value` |
| 11 | `ARENA_INVOKE` | `a=目标句柄`，`b=out`，`c=可选守卫句柄(非 0 且该句柄为空时跳过调用、视为成功)`，`d=返回类型(0=void,1=int,2=ref,3=bool)`，`text=对象类名|声明类::方法|h<句柄>|i<整数>...`（最多 6 实参） |
| 12 | `ARENA_COPY` | `a=源句柄`，`b=out`（把 a 的值原样复制到 b，便于一条命令内保留中间对象） |

所有 Arena 读取在一条主线程命令内完成，中间对象不会被其他插件覆盖。

| op | 名称 | 参数 |
| --- | --- | --- |
| 1 | `BATCH_OP_STRING` | `a=out_slot`，`text=字符串` |
| 2 | `BATCH_OP_FIELD_GET` | `a=对象槽`，`b=out_slot`，`text=类名::字段名` |
| 3 | `BATCH_OP_FIELD_SET_REF` | `a=对象槽`，`b=值槽`，`text=类名::字段名` |
| 4 | `BATCH_OP_FIELD_SET_RAW` | `a=对象槽`，`b=值槽（8 字节）` |
| 5 | `BATCH_OP_CONTAINER_LEN` | `a=容器槽`，`b=out_slot` |
| 6 | `BATCH_OP_CONTAINER_GET` | `a=容器槽`，`b=index`，`c=out_slot` |
| 7 | `BATCH_OP_DICT_GET` | `a=字典槽`，`b=out_slot`，`c=stride`，`d=value_off`，`text=key` |
| 8 | `BATCH_OP_LOAD_OFFSET` | `a=对象槽`，`b=偏移`，`c=out_slot` |

`LOAD_OFFSET` 用于泛型容器等无法按类名解析的字段（例如 `JsonDataList<T>._dic` 在 0x10）。

`FIELD_SET_REF` 与 `ARRAY_SET_REF` 会通过 Python 解析出的 `il2cpp_gc_wbarrier_set_field` 混淆名走 GC 写屏障；找不到时回退普通写入。

## 已验证

在运行中的游戏里用 `TextDataSet` 做回归：

- `_uiList` → 0x10
- `_skillList` → 0x58
- `TextData_SkillPerLevel::desc` → 0x20
- `TextData_SkillPerLevel::name` → 0x28
- `TextData_Skill_CoinDesc::summary` → 0x18
- `TextData_UI::content` → 0x18
- `TextData_Buf::name` → 0x18
- 未知字段 → `None`
- 引用字段 `_uiList` 读/写回一致
- 值类型 `_isLoadedRemote` 读/写一致
- `TextDataSet._uiList._dic` 容器长度 8551
- `dict_get("mainui_main_button0")` 命中，内容 `玻璃窗`
- `SkillList` 字典长度 4576，`dict_get("1010101")` 命中
- 技能 `levelList` 长度 3，`container_get(0)` 后读到技能名 `偏折`
- BATCH 单次执行 11 条：`button0 = 玻璃窗`、`levelList = 3`、技能名 `偏折`
- 引用字段 `_uiList` 走写屏障写入后回读一致
- `make_array("System.String", 2)` + `array_set_ref` 写入 `AAA`/`BBB` 并回读一致

## 后续

通用层已覆盖字段、容器、字典、数组、批量执行。后续交给 SmartP 插件：

- 用类名 + 字段名描述战斗对象；
- BATCH 组装 Snapshot；
- vendor MIT 决策引擎输出 PLAN；
- BATCH / 方法调用执行方案写回与回滚。

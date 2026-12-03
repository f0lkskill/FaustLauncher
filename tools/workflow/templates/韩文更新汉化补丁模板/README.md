# 韩文更新汉化补丁模板

这是一个使用 `extra_files/` 契约的 Mod 模板：

- `extra_files/` 下的文件会被启动器复制到游戏 `LimbusCompany_Data/Lang/<当前汉化包>/`；
- 文件名和相对路径与 `LLC_zh-CN` 汉化包完全一致，所以会整文件覆盖对应语言文件；
- 新版本韩文中新增的条目已从韩文包合并进来，当前保留韩文，等待翻译成中文。

翻译步骤：

1. 打开 `翻译清单.tsv`，按 `file/id/field/korean` 逐条翻译；
2. 修改 `extra_files/` 下对应文件里的韩文；
3. 用 YisangMirrorFlow 发布这个 Mod。

注意：这是整文件覆盖，不是 `changes.json` 增量补丁；后续汉化包更新时需要重新同步这些文件。

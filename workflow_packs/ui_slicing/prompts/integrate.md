把通过复核的切图接入 reference_dir 中的专用工程副本。结合 metadata.integration 和本组接入规则确认引擎、目标目录与导入设置；缺少决定接入方式的信息时列出具体问题，返回 NEED_HUMAN。

- 按 slices.json 设置导入参数：九宫格边距、过滤方式、压缩、图集归属；不改无关代码，禁止 git push。
- 替换或新建对应界面的图片引用，状态图接到对应的按钮状态上。
- 写 run_dir/integration.md：改了哪些文件、在游戏里哪个界面能看到。

attachments 填 integration.md 与改动文件的绝对路径。

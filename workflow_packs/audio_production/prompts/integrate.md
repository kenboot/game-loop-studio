把通过审查的音频接入 reference_dir 中的专用工程副本。结合 metadata.integration 和本组接入规则确认引擎、目标目录、总线与触发位置；缺少决定接入方式的信息时列出具体问题，返回 NEED_HUMAN。

- 只修改接入所需的资源与配置文件，不改无关代码；禁止 git push。
- 设置正确的总线、音量、随机变体、空间化与循环属性，与设计单一致。
- 写 run_dir/integration.md：改了哪些文件、如何在游戏内触发试听。

attachments 填 integration.md 与改动文件的绝对路径。

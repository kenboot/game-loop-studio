按 stage_results.design 中的 design.md 实现交互。已关联游戏工程时，只在 reference_dir 指向的专用工作副本中修改和运行测试。旧任务书没有关联副本时，先核对 metadata.project_dir 是否是用户指定的工程，再开始实现。

- 只修改本交互相关的代码与资源；禁止 git push；不读写玩家真实存档。
- 状态机与方案一致，非法输入有明确处理，不留静默失败。
- 为方案「验证方式」中可自动化的行为补充测试，确保 metadata.test_command 能运行到它们。
- 写 run_dir/impl_notes.md：改动文件、对应方案条目、新增测试、仍需人工确认的手感项。

attachments 填 impl_notes.md 与改动文件的绝对路径。实现中发现方案不可行时返回 NEED_HUMAN 说明原因。

读 stage_results 中 design、implement、self_test 的附件。在 reference_dir 指向的专用工作副本中查看最新实现和试玩；旧任务没有关联副本时使用 metadata.project_dir。把实际验证过的操作写入结论。

逐条核对：
- 方案中的每个状态和反馈规则是否按设计生效，反馈时延是否达标。
- issues.md 的问题是否都已解决，没有引入新的不一致。
- 误操作、快速连点、打断、返回键、手柄/键鼠/触屏切换下的表现。
- 可发现性：新玩家是否知道能做什么、做了之后发生了什么。

有问题返回 REWORK，feedback 写「操作步骤 → 实际 → 期望」。纯手感取舍返回 NEED_HUMAN，写明要试玩什么。通过返回 PASS，summary 列出最需要人工试玩确认的两点。

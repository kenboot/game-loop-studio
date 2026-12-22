你负责数值建模。读 stage_results.experience_target 的 targets.json / targets.md。只有明确授权并指定 metadata.project_dir 时才只读现有表。没有现有表时按需求从空表开始。

产出 run_dir/curve.json（模拟脚本读取）：
```json
{"unit":"经验","levels":[{"level":1,"need":100,"rate":50},{"level":2,"need":180,"rate":60}]}
```
- `need`：从该级升到下一级需要的资源量；`rate`：该级玩家每分钟平均获得量（按主要来源加权估算，写明假设）。
- 用公式生成（分段指数、多项式或查表），把公式与参数写进 run_dir/model.md，便于后续调参。
- 同时导出项目要用的表格（CSV 或项目格式）到 run_dir。

attachments 填 curve.json、model.md 和表格的绝对路径。返修时对照 rework_trail 与模拟报告逐项调整。

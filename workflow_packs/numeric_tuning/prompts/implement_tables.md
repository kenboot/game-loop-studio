把 stage_results.model_tables 中通过评估的表格落到 metadata.table_paths 指定的目标表。使用 reference_dir 中的专用工作副本；旧任务未关联副本时核对 metadata.project_dir。目录或表名不清楚时返回 NEED_HUMAN。

- 只修改目标数值表，不改逻辑代码；保留表头、注释与格式；禁止 git push。
- 写 run_dir/table_diff.md：逐表列出修改的行、旧值与新值。
- 项目有表格校验或导表命令（metadata.table_check）时运行它，并附上输出。

attachments 填 table_diff.md 与改动文件的绝对路径。

交付 dialogue.json 和 routes.md。JSON 形如 {"entry":"ask","nodes":[{"id":"ask","text":"要进港吗？","choices":[{"label":"进港","next":"dock"}]},{"id":"dock","text":"缆绳落下。","ending":true}]}。
每个节点有唯一 id 和非空 text。非结局节点提供一个或多个有不同文字的 choices，结局节点标记 ending 为 true，不再提供出口。反馈重试可以回到之前的节点，但玩家必须有能结束的走法。按任务书的结局数量与选择代价编写。在 routes.md 列出起点、选择、结局和玩家看到的反馈。

在 run_dir 保存本轮文件。指定了 metadata.delivery 时，同时将成品放入该目录下以 external_id 命名的子目录。attachments 中为每个产物填写一个可打开的绝对路径，优先使用正式交付副本。资料不足时返回 NEED_HUMAN 并写出缺少的信息。

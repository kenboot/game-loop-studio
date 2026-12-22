逐键翻译 metadata.source_strings，保留所有键及 {name} 形式的命名占位符（含重复次数），可根据译入语言调整顺序。遵循 metadata.target_locale，按 metadata.max_chars 中逐键上限控制长度。
交付 strings.json，形如 {"locale":"en","strings":{"bag.full":"Bag full","coin":"{name} earned {count} coins"}}。另写 glossary.md 说明关键术语、语气与有歧义的原文。返修时按反馈中的键修改。多复数或复杂引擎格式需先与负责人确认。

在 run_dir 保存本轮文件。指定了 metadata.delivery 时，同时将成品放入该目录下以 external_id 命名的子目录。attachments 中为每个产物填写一个可打开的绝对路径，优先使用正式交付副本。资料不足时返回 NEED_HUMAN 并写出缺少的信息。

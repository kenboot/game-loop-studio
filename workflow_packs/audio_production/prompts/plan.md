## 本流程的拆解规则（音频）

- 一个任务对应一个声音事件或一首音乐（含其随机变体），不要把整个关卡的声音放进一个任务。
- 每个任务写 `metadata.audio` 技术规格：`sample_rate`、`channels`、`min_sec`、`max_sec`、`peak_max_db`（默认 -1）、`rms_range_db`（如 [-24,-12]）、`loop`、`variants`、`name_pattern`（正则）。
- 同一类声音（例如脚步）共用规格时，用容器任务的 metadata 写一次，`parallel: true` 并行制作。
- 依赖：音乐的过渡段依赖主循环；UI 音效集可依赖一个「风格基准音」任务先定调。

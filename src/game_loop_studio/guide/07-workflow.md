# 流程编排与流程包

每个任务组有自己的一套流程。流程编排页编辑的是顶部所选任务组的流程；其他任务组和模板的流程可以在「流程」下拉框只读查看。

## 在界面里编排

- **流程编排** 页：点击阶段的通过或返修出口，再点目标阶段连线，也可以直接拖线或在右侧选择目标；选「未连接」断开出口。
- 选中连线或阶段后按 Delete 删除；Ctrl+Z 撤销，Ctrl+Shift+Z 或 Ctrl+Y 重做。
- 草稿自动保存，关窗后可以继续编辑；其他窗口改过草稿、运行版本已更新或磁盘文件被改动时，会提示先处理冲突。
- 点击 **校验并应用** 后，后续派单使用新版本。在途阶段保留领取时的版本，修改它自身的定义或更换流程包路径要等回件。其他阶段可先调整。冻结项会在恢复时检查原阶段是否仍然存在。
- **编辑 YAML** 可直接修改草稿源码；**从磁盘重载草稿** 读取外部（例如 AI）修改过的 workflow.yaml。

## 逻辑核验与按任务书设计

格式校验只管写得对不对；**逻辑核验** 管跑起来会不会出事。流程编排页的提示行实时显示核验结果（悬停看全部），应用前有错误会先提醒。

| 级别 | 问题 | 为什么 |
|---|---|---|
| 错误 | 返修回路里没有制作阶段（脚本打回给脚本、复核打回给复核） | 没人改东西，只会原样重跑到返修上限 |
| 错误 | 返修出口指向下游 | 打回后永远回不到发问的阶段 |
| 错误 | 脚本校验返修给自己 | 同样的输入再判一遍，结论不变 |
| 提醒 | 复核或校验没有返修出口 | 判了不合格也打不回去，只能找人 |
| 提醒 | 交付在结束前没有任何核对；连续两次签收；先模型复核再跑零额度脚本 | 漏检或浪费额度、打扰 |
| 提醒 | 提示词过短；没有工人具备所需能力；返修上限过高；最坏调用次数过多 | 工人只能猜，或卡住、费额度 |

核验同时给出每项顺利时和最坏时要调用几次模型、找几次人，用来比较流程效率。

**按任务书设计**：任务书预览的「流程建议」里点 **让 Loop 助手设计流程**。Loop 助手按「每个制作阶段后先放零额度基础核验、再模型复核、最多一次人工签收、返修指回制作阶段、上限 2–3 次」编排，并为每个阶段写提示词。设计结果必须通过格式和逻辑核验，不通过就把问题退给它改，最多两轮，仍不通过不会应用。工作区这类底层配置不由 Loop 助手决定：程序从各任务的交付目录推出可写的供方工作区（已有流程里包含全部交付目录的可写工作区优先，否则取这些目录共同的上级目录，从不用整个磁盘），让制作阶段在其中工作，并开启无人值守的工具权限。复核阶段不会因此获得写权限。以前由 Loop 助手设计、缺这一层的流程，调度启动时会自动补上，并在事件里记一条。

**基础核验** 是程序自带的零额度脚本，模型不能自己写校验脚本（自己写的可能永远判通过）。它核对制作阶段登记的交付：没有登记文件、文件不存在或为空、残留 TODO / 待补等占位、JSON 读不出来、缺少工作项 `metadata.outputs` 要求的文件，都会打回。它只认事实，不评价质量，质量交给后面的复核。

## 新建与导入任务组

- **管理 → 新建任务组**，流程默认「先不定流程」：任务组先带一个占位流程（制作交付 → 人工签收 → 已完成），不用在新建时编排。导入任务书、拆分出工作项后，任务书预览的「流程建议」会按拆分结果推荐已有流程，或让 Loop 助手设计一套，开工前一键换上；流程编排页也会提示流程还没定。已确定要用的模板或已有任务组的流程，也可以在新建时直接选。
- **管理 → 导入流程包为任务组…**：选择流程包目录中的 workflow.yaml，同目录的 items.json 会一并导入。保留这个目录，它是编辑、校验以及查找脚本和提示词的位置。相同流程 id 会同步到已登记的任务组。
- **设置 → 项目与任务组 → 数据管理 → 导入与同步** 中可「导出可运行示例」，得到一个完整的示例包。

## workflow.yaml 结构

```yaml
schema_version: 1
id: my_flow                 # 稳定的流程 id，也是包目录名和收件箱目录名
name: 我的项目 · 我的任务组  # 「项目 · 任务组」，导入时据此归入项目
description: 一句话说明
entry: produce              # 入口阶段，省略时为第一个阶段
capabilities: {produce: 制作, review: 复核, verify: 脚本校验}
defaults: {timeout_sec: 1800, rework_cap: 3}
planning: {prompt_file: prompts/plan.md}       # 可选：AI 拆分时的拆解规则
importer: {script: scripts/import.py, label: 同步清单}  # 可选：read_items(**options) 返回任务列表
workspaces:
  game: {path: 'E:/my-game', access: read}
  supplier: {path: 'F:/Assets', access: write}
context_files:
  - {id: history, workspace: game, rel_path: docs/HISTORY.md, anchor: '#notes', mode: read}
stages:
  - id: produce
    name: 制作交付
    kind: agent             # agent | script | human_gate | terminal
    required_capabilities: [produce]
    prompt_file: prompts/produce.md
    transitions: {PASS: check}
  - id: check
    name: 脚本校验
    kind: script
    script: scripts/check.py
    required_capabilities: [verify]
    max_reworks: 5
    transitions: {PASS: done, REWORK: produce}
  - id: done
    name: 已完成
    kind: terminal
```

## 类型化模板：输入、字段与交付

流程可以在顶层声明三段（都可省略），客户就不需要在工单里写路径，规格在开工前一次校验：

```yaml
inputs:            # 开工前交进项目库的文件槽位
  - {id: reference, label: 参考音频, kinds: [.wav, .mp3], many: true}
  - {id: spec, label: 规格表, kinds: [.md], required: true}
fields:            # 每个工作项的 metadata 字段，点号表示嵌套
  - {id: audio.channels, label: 声道, type: choice, choices: [1, 2], required: true}
  - {id: audio.sample_rate, label: 采样率, type: integer, profile: audio.sample_rate, default: 48000}
deliverables:      # 每个工作项必须交进交付目录的文件
  - {id: audio, label: 音频文件, pattern: "*.wav", required: true}
```

| 段 | 字段 | 说明 |
|---|---|---|
| `inputs` | `id`、`label`、`kinds`、`required`、`many` | `kinds` 是允许的扩展名；`required` 的槽位没有文件不能确认任务书；`many: false` 只保留最新放进来的一个文件 |
| `fields` | `id`、`label`、`type`、`choices`、`required`、`default`、`profile` | `type` 为 `text`、`integer`、`number`、`boolean`、`choice`、`list`；取值顺序为工作项 → 工作室档案的 `profile` 键 → `default` |
| `deliverables` | `id`、`label`、`pattern`、`required` | `pattern` 是交付目录内的相对文件名或通配；`required` 的会写进每个工作项的 `metadata.outputs`，没交齐不能完成 |

规划工人拆解任务书时会看到这些字段和槽位。

## 阶段可用字段

| 字段 | 说明 |
|---|---|
| `kind` | `agent`、`script`、`human_gate`、`terminal` |
| `transitions` | `PASS` 必填（终点除外），`REWORK` 指向返修阶段；`NEED_HUMAN: __HUMAN__`、`BLOCKED: __BLOCKED__` 进入人工决定 |
| `required_capabilities` | 接单工人必须具备的能力标签，须在 `capabilities` 中声明 |
| `prompt_file` / `script` | agent 的提示词 / script 的脚本，包内相对路径 |
| `question` | human_gate 显示给你的签收问题 |
| `max_reworks` | 本阶段返修上限，默认取 `defaults.rework_cap` |
| `timeout_sec` | 超时秒数。不填时：制作阶段（不是复核的模型阶段）取 `defaults.produce_timeout_sec`，默认一小时，且不短于 `defaults.timeout_sec`；复核和脚本阶段取 `defaults.timeout_sec`，默认 1800 秒 |
| `requires` | 本阶段开工前必须填好的工单字段，例如 `[delivery, budget.max_triangles]`。缺了不派单，显示「等待补全工单」，补齐后自动开工；规划任务书时会提示规划工人填上 |
| `skip_if` | `item.metadata.字段 == '值'` 或 `!= '值'`，满足时直接跳到通过出口 |
| `workdir` | 本项工作区。游戏工程仅供外部只读参考 |
| `locks` | 额外的资源锁名称，防止两件工作同时占用同一工具 |
| `lock_scope` | 这个阶段锁多大范围。默认 `delivery`：在可写的普通工作区里，只锁本项的交付目录（`metadata.delivery` 在工作区内时），不同工作项可以同时制作，同一项仍互斥；没有交付目录的工作项锁整个工作区。阶段会写共用文件（总表、清单）时填 `workspace`，锁整个工作区。目录锁按包含关系判断：锁整个工作区的运行要等里面的交付目录都空出来 |
| `worker_routes`、`review_order` | 已不再写在流程里：谁优先接哪个阶段属于任务组的安排，在「管理 → 任务组设定 → 阶段分工」与「设置 → 验收指派」设置。旧流程里的这两项在应用时自动迁过去并从文件中删除 |
| `use_item_pin` | 是否沿用工作项的指定工人，复核阶段默认不沿用 |
| `sandbox_mode` | Codex 沙箱：`read-only`、`workspace-write` |
| `unattended_tools` | Antigravity 免确认使用工具 |
| `prepare_script` | 模型工作前先运行的准备脚本（例如截图），结果作为证据交给工人 |
| `rework_prompt` | 返修轮附加给工人的提示 |
| `changed_outputs` | 制作回报通过时，交付目录（`metadata.delivery`）下这些文件必须有变化，否则转为阻塞 |
| `scene_review_prompt` | 在正式工作副本做现场复验时附加的提示词 |
| `ui` | 画布坐标 `{x, y}`，省略时自动排版 |

校验规则：所有阶段须能从入口到达，沿 PASS 最终到达终点；PASS 不能形成无限循环，回路请用 REWORK。

内置的本地演练包在调度启动时会自动升级你没改过的文件；改过的文件保留不动，并在事件里注明。

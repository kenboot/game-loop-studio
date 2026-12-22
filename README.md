# Game Loop Studio · 游戏开发工作台

**把一批游戏素材或设计任务交给脚本和 AI 分工，自动检查、按意见返修，最后集中验收。**

[**下载 Windows x64 安装包 · v0.2.0**](https://github.com/kenboot/game-loop-studio/releases/download/v0.2.0/Game-Loop-Studio-0.2.0-win-x64-setup.exe)　·　[最新发布与校验值](https://github.com/kenboot/game-loop-studio/releases/latest)　·　[源码 ZIP](https://github.com/kenboot/game-loop-studio/archive/refs/tags/v0.2.0.zip)　·　[English](docs/english.md)

中文桌面界面，支持 Windows 10 / 11 x64。**安装版自带 Python，离线演练无需登录、联网或 API Key。** 真实 AI 任务需要自行配置服务，可能产生费用。

[跟着截图跑演练](#先跑通三件小事)　·　[看一次音效返修](#四个音效如何交付)　·　[浏览九套模板](#九套模板都附有可改的任务书)　·　[查看环境要求](#要装什么)　·　[排查问题](#遇到问题先看这里)

比如要交付 30 个界面音效。你可以把采样率、声道和最长时长写进任务书，让制作工人逐件交付 WAV。本地脚本检查规格，超长的那一件带着实测值退回制作。你可以在任务板上看到哪几件在排队、返修过几次、哪几件值得现在戴上耳机听。

![音频制作流程图。绿色实线连接通过后的阶段，橙色虚线将不合格的素材送回制作。](docs/images/template.png)

## 先跑通三件小事

1. 下载上面的 **`Game-Loop-Studio-0.2.0-win-x64-setup.exe`**，双击安装，打开 Game Loop Studio。默认安装在当前用户目录。发布包未做代码签名，可先按[安装指南](docs/install.md)核对 SHA-256。只想用工作台，下载这一个文件就够了。
2. 在欢迎页点 **打开演练任务板**，然后点右上角 **开始派单**。首次使用无需安装任何 AI 工具。
3. 观察任务板。`DEMO-01` 直接通过。`DEMO-02` 第一次缺少尺寸，脚本退回，补齐后通过。`DEMO-03` 等前两件完成，再停在人工签收。**此时应是 2 件已完成、1 件需你决定。**
4. 点 **开始集中处理**，查看核对记录，点 **批准进入下一阶段**。看到 **3 件已完成** 即跑通。去 **工作汇报** 生成汇报，或按 **F1** 查看当前页说明。

下图按操作顺序排列。点击任一截图可查看原图。

| 欢迎页 · 直接进入本地演练 | 任务板 · 看到 2/3 就可以签收 |
| --- | --- |
| ![首次使用向导，上方的「打开演练任务板」可跳过模型配置。](docs/images/welcome.png) | ![两件已完成，DEMO-03 等待人工签收。点黄色提示栏右侧的「开始集中处理」。](docs/images/demo-board.png) |
| **需你决定 · 核对后批准或打回** | **工作汇报 · 确认三件全部完成** |
| ![人工签收页说明停下的原因和工人结论，右下角可附意见打回或批准进入下一阶段。](docs/images/demo-approval.png) | ![演练汇报显示完成 3 件，人工处理 1 次。本地脚本共回件 8 次，其中返修 1 次。](docs/images/demo-report.png) |

## 适合解决哪些问题

| 遇到的麻烦 | 工作台怎么处理 |
| --- | --- |
| 需求散在对话、表格和文件夹里，改过几版后验收标准说不清 | 粘贴需求或导入任务书，确认每件的输入、交付物、依赖和验收标准。也能从收件箱接收外部 Agent 写的任务书 |
| 批量产出后，要挨个打开文件查尺寸、缺字或参数 | 把可量化的检查交给本地脚本。保留每轮交付、检查记录和返修意见 |
| 工作卡住时，看不出在等前置、等额度还是等人 | 任务板显示候选顺位、执行人和等待原因。按工人能力、并发限制和资源锁派单，限流后进入冷却 |
| 反复复制提示词，上一轮指出的问题下一轮又出现 | 通过流程图或 YAML 设置通过和返修去向、次数上限。把意见带回指定阶段，待人工判断的事项集中处理 |
| 想知道时间花在哪儿 | 按任务组查看执行、排队、等人和返修情况。用量按服务商回报或估算展示，实际账单以服务商为准 |

数据保存在本机。适合独立开发者、游戏内容团队和负责批量验收的人。每个**项目**可以包含多个**任务组**，每组有自己的流程，每一行是一个**工作项**。游戏内接入、实际运行效果和最终发布由项目团队验证。

| 工人与额度 · 查看接单状态和并发上限 | 复盘与绩效 · 区分执行和等待时间 |
| --- | --- |
| ![本地脚本可派单，模型工人处于停用状态。下方列出最近的调度事件。](docs/images/workers.png) | ![演练完成 3 件，用量为零，耗时按执行、排队、等待人工拆分。](docs/images/done.png) |

## 从演练换到自己的工作

**想先浏览流程**　点 **流程编排 → 流程**，选一套模板。点阶段看它读什么、谁来做、通过或返修走哪条线。点 **用这个流程新建任务组** 即可复制。原模板保留。

**想自己控制每个阶段**　从 **管理 → 从模板新建任务组** 开始。新组默认暂停，先打开随附的示例任务书，换成自己的规格、输入和交付路径。到 **工人与额度** 配置制作和复核工人，核对权限、费用与阶段分工，再确认任务书，先派一件试跑。

**只想提需求、收文件**　音频制作和 UI 切图落地另有简化入口。配置好工人后，从 **输入需求** 交原稿、回答开工问题，点 **开始制作**。此模式跳过中途人工签收。到 **结果与意见** 逐件查看、提意见或导出，在 **交付报告** 查看未完成的原因。[交付操作说明](src/game_loop_studio/guide/14-customer.md)

### 四个音效如何交付

这组截图来自仓库里的[港口音效样例](workflow_packs/audio_production/certification/sample.json)。制作和复核使用[预录回复](workflow_packs/audio_production/certification/replies.json)，本地脚本实际检查样例 WAV。你可以从简化入口提交一批需求，也可以打开任务书逐件核对规格。

| 输入需求 · 写清四种声音和时长 | 任务书 · 核对每一件的验收标准 |
| --- | --- |
| ![铜铃、缆绳、海鸥和踩木板拆成 4 件工作，每件要求单声道、0.5 到 2 秒。](docs/images/customer.png) | ![码头铜铃的任务详情列出两下铃声的听感要求、48 kHz 采样率和峰值上限。](docs/images/audio-brief.png) |

**只有铜铃需要重做。** 第一版 `bell.wav` 的峰值接近 0 dBFS，超过了 −1 dBFS 的上限。工作台把实测值带回素材制作阶段。降低电平并重新导出后，脚本复检通过，其他三件照常推进。

| 返修时 · 右侧显示实测值和上限 | 复检后 · 查看同一件的每轮记录 |
| --- | --- |
| ![铜铃回到素材制作阶段，详情中列出 bell.wav 的峰值和限制。](docs/images/audio-rework.png) | ![四件均已完成。铜铃的运行记录从下往上依次显示首次导出、返修、降低电平、复检通过和复核通过。](docs/images/audio-history.png) |

交付后，想把第二下铃声再调轻一点，可以在 **结果与意见** 选中铜铃，点 **对这一件提意见**。要接入游戏，打开 **交付报告** 找到成品和接入清单。

| 结果与意见 · 单件提意见或整批导出 | 交付报告 · 定位成品和接入清单 |
| --- | --- |
| ![结果页显示港口音效已完成 4/4 件，列出每件的 WAV 和声音设计单。](docs/images/audio-results.png) | ![交付报告中选中了 bell.wav，可以打开文件、复制路径或查看 handoff.json。](docs/images/audio-handoff.png) |

### 九套模板，都附有可改的任务书

| UI 切图落地 · 松石主题 | 任务与分支对话 · 夜航主题 |
| --- | --- |
| ![从切图清单到导出、规格校验、设计稿对照和界面签收，虚线指向返修阶段。](docs/images/ui-slicing.png) | ![先编写任务与对话树，再检查分支可达性、逐路线试读，最后交给叙事策划签收。](docs/images/quest-dialogue.png) |

| 模板与示例任务书 | 具体能检查或交付什么 |
| --- | --- |
| [音频制作](workflow_packs/audio_production/example_brief.json) | WAV 采样率、声道、时长、峰值、静音、循环接缝，最后试听 |
| [UI 切图落地](workflow_packs/ui_slicing/example_brief.json) | PNG 和切图清单，核对数量、命名、宽高、透明通道、倍率和九宫格边距 |
| [美术界面落地](workflow_packs/ui_art_landing/example_brief.json) | 从设计稿拆出规格与资源，检查尺寸、透明通道、体积和九宫格 |
| [交互逻辑打磨](workflow_packs/interaction_polish/example_brief.json) | 现状走查、交互方案、状态变化和验证清单 |
| [数值体验优化](workflow_packs/numeric_tuning/example_brief.json) | 数值表与模拟报告，定位等级耗时异常、突跳和区段偏差 |
| [关卡布局与动线](workflow_packs/level_layout/example_brief.json) | 二维灰盒图，检查起点到出口、目标点的可达性和最短步数 |
| [任务与分支对话](workflow_packs/quest_dialogue/example_brief.json) | 对话树，检查无效跳转、孤立节点、无法退出的循环及结局数 |
| [游戏文本本地化](workflow_packs/game_localization/example_brief.json) | 译文键名、缺漏、命名占位符和逐键长度限制 |
| [小说创作](workflow_packs/novel_writing/example_brief.json) | 设定、角色、章节和多轮审稿，检查字数、重复短语、引号及占位符 |

仓库附带上述通用模板、[本地演练](workflow_packs/local_demo/workflow.yaml)和测试样例。模板中的制作与复核步骤通常需要对应能力的外部工具或模型。音频和 UI 切图另附可重复的离线交付回放，使用预录回复和真实校验脚本。回放通过只验证流程与样例，生成质量取决于实际工具、模型和输入。

## 要装什么

| 用法 | 准备 |
| --- | --- |
| 安装版、离线演练 | Windows 10 / 11 x64 桌面，建议数据盘至少留 5 GB。不需要另装 Python、Node.js、游戏引擎或模型 |
| 源码版 | 标准 CPython 3.12、3.13 或 3.14 x64。将 ZIP 完整解压到可写目录，双击 `start.cmd`。首次联网安装[锁定依赖](requirements.txt)，以后可直接用生成的启动程序 |
| 模型阶段 | 可选 Codex、Antigravity、Kimi Code、ChatGPT API 或[适配器](src/game_loop_studio/guide/13-adapters.md)。在 **工人与额度** 选择安装或指定程序路径，完成登录并启用。ChatGPT API 的工具执行还依赖独立的 Codex CLI |
| 自定义流程 | 按流程准备相应工具、脚本和目录。涉及实机截图时需要有可用桌面会话 |

**只查登录** 不调用模型。**测试连接**、AI 拆分、Loop 助手、真实模型阶段和 `simulate --preflight` 可能发送内容给所选服务、消耗额度。只导入可信的流程包、脚本与适配器，它们可以在本机执行命令。[权限与数据说明](SECURITY.md)

## 遇到问题先看这里

| 现象 | 先做这一步 |
| --- | --- |
| 下载 ZIP 后找不到程序 | 普通用户下载上面的 `setup.exe`。GitHub 的 Source code 是源码，`Qt-6.12.1-sources.zip` 是第三方源码 |
| 窗口打不开或想确认环境 | 安装目录双击 `Check-Installation.cmd`。源码目录运行 `.\start.cmd --doctor`。自检会在临时库检查 Qt、九套模板、返修、签收和汇报，不动现有项目 |
| 演练停在 2/3 | 正在等你签收。点 **开始集中处理**。侧栏缺少 **需你决定** 时，在 **设置 → 应用 → 运行行为** 开启专家页面 |
| 自己的任务一直没开始 | 检查任务书已确认、当前组已开始派单、前置已完成。到 **环境检测** 和 **工人与额度** 看能力标签、登录、冷却与磁盘空间 |
| 文件在哪，升级会丢吗 | 在工作项详情点 **打开交付文件与日志**。默认安装版数据在 `%LOCALAPPDATA%\Game Loop Studio\data`，源码版在仓库的 `data`。升级前退出工作台与后台调度，并备份数据和外部交付目录 |

[安装、校验、更新与备份](docs/install.md) · [详细排障](src/game_loop_studio/guide/12-troubleshooting.md) · [提交脱敏问题](https://github.com/kenboot/game-loop-studio/issues/new/choose)

## 继续阅读

- **使用者**　[快速开始](src/game_loop_studio/guide/01-start.md) · [环境与账号](src/game_loop_studio/guide/02-prerequisites.md) · [人工决定](src/game_loop_studio/guide/05-human.md) · [全部模板](src/game_loop_studio/guide/06-templates.md) · [复盘](src/game_loop_studio/guide/09-insights.md)
- **自动化与扩展**　[写任务书](src/game_loop_studio/guide/04-briefs.md) · [流程编排](src/game_loop_studio/guide/07-workflow.md) · [脚本与回件约定](src/game_loop_studio/guide/08-contract.md) · [命令行](src/game_loop_studio/guide/11-cli.md)
- **开发者**　[构建与贡献](CONTRIBUTING.md) · [Windows 自动测试](https://github.com/kenboot/game-loop-studio/actions/workflows/windows.yml) · [版本记录](CHANGELOG.md)

本项目原创代码、文档和示例采用 [MIT 许可](LICENSE)。安装包随附的 Python、Qt、PySide6 等组件保留各自的许可，详见[第三方声明与对应源码](THIRD_PARTY_NOTICES.md)。

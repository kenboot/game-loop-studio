# 安装、检查和迁移

[回到工作台首页](../README.md) · [发布页](https://github.com/kenboot/game-loop-studio/releases/latest) · [离线演练步骤](../src/game_loop_studio/guide/01-start.md) · [详细排障](../src/game_loop_studio/guide/12-troubleshooting.md)

## 我该下载哪个文件

| 文件 | 用途 |
| --- | --- |
| [Game-Loop-Studio-0.2.0-win-x64-setup.exe](https://github.com/kenboot/game-loop-studio/releases/download/v0.2.0/Game-Loop-Studio-0.2.0-win-x64-setup.exe) | Windows 用户只需这一个安装程序，附带 Python 与界面运行库 |
| [SHA256SUMS.txt](https://github.com/kenboot/game-loop-studio/releases/download/v0.2.0/SHA256SUMS.txt) | 对照本地下载文件，判断内容是否和发布文件一致 |
| [Source code (zip)](https://github.com/kenboot/game-loop-studio/archive/refs/tags/v0.2.0.zip) | 想改代码、自己打包或阅读模板时选它 |
| [Qt-6.12.1-sources.zip](https://github.com/kenboot/game-loop-studio/releases/download/v0.2.0/Qt-6.12.1-sources.zip) | Qt、PySide6 和 Shiboken6 对应源码。运行时不需要 |
| `latest.json` | 供可选的更新检查使用。默认关闭自动检查 |

## 安装版

支持 Windows 10 / 11 x64 桌面。预留至少 5 GB 的数据盘空间较合适，低于 1 GB 时启动检查会阻止派单。素材、原稿副本、记录和返修历史会额外占用空间。当前没有 macOS、Linux 或 ARM64 原生安装包。

1. 从上面的官方仓库下载同一版本的 EXE 和校验文件。发布包未做代码签名。若系统提示未知发布者，先核对来源和下载内容。请遵守设备的安全策略，无需关闭安全防护。
2. 在下载目录打开 PowerShell。下面的第一行输出 SHA-256，第二行列出发布方给出的值，找到同名文件逐字核对，大小写不影响比较。若不同，请停止运行并重新下载。校验值用于核对完整性，不能代替发布者数字签名。

```powershell
Get-FileHash .\Game-Loop-Studio-0.2.0-win-x64-setup.exe -Algorithm SHA256
Get-Content .\SHA256SUMS.txt
```

3. 双击安装程序。默认安装到当前用户的 `%LOCALAPPDATA%\Programs\Game Loop Studio`，无需管理员权限。自定义位置请选择空的、可写的本地目录。可从开始菜单打开工作台。
4. 在欢迎页选择 **打开演练任务板 → 开始派单**。等两件完成后，点 **开始集中处理 → 批准进入下一阶段**。旧数据目录可以从 **管理 → 首次使用向导** 回到向导。想重复验证请使用下面的自检，原演练进度会保留。

### 一键自检

程序目录内双击 `Check-Installation.cmd`。若用的是默认路径，也可在 PowerShell 中执行下列命令。安装版无需激活虚拟环境，命令行入口没有全局加入 PATH。

```powershell
$studio = "$env:LOCALAPPDATA\Programs\Game Loop Studio\game-loop-studio.cmd"
& $studio --version
& $studio doctor
```

看到 `内置模板 · 9 套`、`完成 3/3，返修 1 次` 和 `自检通过`，表示本机运行库、Qt 窗口渲染、本地脚本、签收和汇报可用。自检用临时数据，不会替你批准真实工作。模型登录和引擎实机效果需要单独确认。

## 源码版

1. 安装标准版 [CPython for Windows](https://www.python.org/downloads/windows/) 3.12、3.13 或 3.14 x64，带 pip 和 venv。选择常规含 GIL 的解释器。在终端里用 `py -0p` 或 `python --version` 确认。
2. 完整解压源码 ZIP，放到普通用户可写的目录，例如 `D:\Tools\GameLoopStudio`。不要在压缩包预览中直接运行。双击 `start.cmd`，第一次需联网下载依赖。程序在仓库下创建 `.venv`，并尝试使用系统 .NET Framework 4 C# 编译器生成启动器。没有编译器时仍可用 `start.cmd`。
3. 如需仅验证安装，在源码根目录执行下列命令。第二行回放音频和 UI 切图的样例流程，第三行列出可用模板。

```powershell
.\start.cmd --doctor
.\.venv\Scripts\game-loop-studio.exe certify
.\.venv\Scripts\game-loop-studio.exe templates
```

- 依赖版本异常或缺文件，运行 `.\start.cmd --repair --doctor`。更换 Python 或移动源码目录后，退出程序，把 `.venv` 改名，再运行 `start.cmd`。保留 `data`。
- 若首次解压后遇到 DLL 被其他进程占用，程序会短暂重试。仍失败时关闭占用程序，重新自检并检查原始报错。请保留系统安全防护。
- pip 无法下载时检查网络、代理、系统时间和证书。受限网络可在能联网的电脑上下载同一版官方安装程序，核对校验值后复制过去。
- PowerShell 默认可能不显示 UTF-8 管道内容。可直接在终端里运行命令，或在支持 UTF-8 的终端打开输出文件。

## 更新、备份、换电脑

从 **设置 → 应用 → 运行行为 → 版本更新** 可直接打开 GitHub 发布页。按需勾选后，每天首次启动会读取最新版本清单，只提示，不自动安装。取消勾选即可关闭。

| 默认位置 | 存放内容 |
| --- | --- |
| `%LOCALAPPDATA%\Game Loop Studio\data` | 安装版数据库、任务、流程副本、运行记录、交付库和设置 |
| 源码目录下的 `data` | 源码版默认数据，与安装版分开 |
| `%LOCALAPPDATA%\Game Loop Studio\tools` | 按需下载的托管命令行工具 |
| 自选的外部工作区、导出目录 | 你指定位置的文件，单独备份 |

设置过 `GLS_DATA_DIR` 或指定过 `--data-dir` 时，以实际目录为准。在 **使用指南** 查看当前路径。迁移或升级时按以下顺序操作。

1. 暂停派单，等待正在执行的工作结束，从托盘退出工作台和调度。避免两个版本同时写入同一数据目录。
2. 在安全位置复制整个数据目录及外部交付目录，保留原件。不要只复制 `studio.db`，也不要把备份放进公开 Git 仓库。账号凭证可能与原 Windows 用户绑定，换电脑后重新登录。
3. 安装版使用新安装包进行升级，默认保留数据。发现本地修改的程序文件时，先另存修改内容，按提示处理冲突。源码版把新版解压到新目录，先完成 `--doctor`，再使用数据副本验证。首次打开可能迁移数据库，回退旧版请恢复升级前的备份。
4. 确认项目、任务组、交付目录和工人登录可用，再恢复派单。移动目录后检查流程中已有的绝对路径。
5. 普通卸载可在 Windows **设置 → 应用** 中完成，默认保留工作数据。仅在确定不再需要时才清理自己的数据目录。

## 需要帮助时

先查看[常见问题](../src/game_loop_studio/guide/12-troubleshooting.md)。提交公开问题时只保留版本、Windows 版本、最短复现步骤和脱敏后的首条报错。不要上传数据库、完整日志、账号、原稿、运行目录或凭证。

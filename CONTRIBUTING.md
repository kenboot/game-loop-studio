# 参与开发

欢迎提交能复现的问题、模板改进与测试。提问前可先看[安装指南](docs/install.md)和[常见问题](src/game_loop_studio/guide/12-troubleshooting.md)。请用虚构的最小样例，切勿提交自己的数据库、真实项目、原稿、账号或原始日志。

## 本地环境

在 Windows x64 安装标准 CPython 3.12–3.14，解压或克隆代码到可写目录。以下 PowerShell 命令均从仓库根目录执行，不需要激活虚拟环境。

```powershell
.\start.cmd --doctor
$py = '.\.venv\Scripts\python.exe'
& $py -m pip check
& $py -m game_loop_studio certify
& $py tests/run.py
```

`doctor` 用临时数据库检查依赖、窗口渲染、模板、派单、一次返修和模拟签收。`certify` 用预录回件和真实脚本验证音频与 UI 切图。`tests/run.py` 为各模块启动隔离的 Qt 离屏进程。三项都无需模型账号。仅运行单个模块可用以下命令。

```powershell
& $py -m unittest discover -s tests -p test_public_release.py
```

## 代码地图

| 修改目标 | 从这里读起 |
| --- | --- |
| 首次启动和界面 | [setup_ui.py](src/game_loop_studio/setup_ui.py)、[ui.py](src/game_loop_studio/ui.py)、[nav.py](src/game_loop_studio/nav.py) |
| 流程与调度 | [workflow.py](src/game_loop_studio/workflow.py)、[scheduler.py](src/game_loop_studio/scheduler.py)、[daemon.py](src/game_loop_studio/daemon.py) |
| 工人及回件 | [runner.py](src/game_loop_studio/runner.py)、[接口约定](src/game_loop_studio/guide/08-contract.md) |
| 本地存储与升级 | [schema.py](src/game_loop_studio/schema.py)、[schema.sql](src/game_loop_studio/schema.sql)、[packs.py](src/game_loop_studio/packs.py) |
| 安装和更新 | [packaging.py](src/game_loop_studio/packaging.py)、[install_files.cs](src/game_loop_studio/install_files.cs)、[updates.py](src/game_loop_studio/updates.py) |

- 修改派单或验收逻辑时，覆盖正常通过、返修、被阻塞和恢复路径。变更数据库结构请给旧库增加迁移测试。
- 新的本地流程包默认会被 Git 忽略。确需贡献通用模板时，只放自行创作或允许再发布的示例文件。同步维护 `.gitignore`、`packs.PUBLIC_TEMPLATES`、`pyproject.toml` 的逐文件清单和模板说明。加入交付页时还要提供回放样例。
- [Windows CI](.github/workflows/windows.yml) 覆盖三个 Python 版本，在 3.14 上另外构建并测试安装器。请在提交前复查 `git diff --cached`，运行 `& $py tools/check_release.py` 检查暂存区的路径、文件类型、流程清单和常见误提交。截图和用例内容仍需人工逐项核对。

## 在干净检出目录构建 Windows 发行包

使用官方 Windows x64 标准版 CPython 3.14、系统 .NET Framework 4 编译器和 [requirements.txt](requirements.txt) 中的固定版本。避免在带自定义标准库、开发工具或私人工作目录的环境里打包。先完成上面的测试，再执行以下命令。

```powershell
& $py -m game_loop_studio build-installer
$setup = Get-ChildItem .\build\installer -Filter 'Game Loop Studio Setup *.exe'
& $py tools/smoke_installer.py $setup.FullName
& $py tools/qt_sources.py
& $py tools/release_assets.py
```

- 构建器先回放交付模板，在临时目录准备独立的 Python、Qt 和工作台，并使用随包解释器执行自检。安装器测试在独立的中文路径安装，验证窗口、演练、回放、覆盖安装、卸载和数据保留，不注册快捷方式或卸载项。
- Qt 源码工具按 [上游归档和许可](THIRD_PARTY_NOTICES.md) 下载并逐个核对 SHA-256，另行生成对应源码 ZIP。升级依赖时重新核实许可证、归档、插件范围和版本，更新锁定文件与声明。
- 最后一步把四个待上传的文件写入 `dist/release`，已存在文件时会停止。发布前检查版本号、所有下载链接、安装包内容和校验值。只发布已验收的安装程序、对应第三方源码、更新清单和校验文件。请勿上传整个构建目录。

# 随附软件与许可

Game Loop Studio 的原创代码、文档与示例采用 [MIT](LICENSE)。以下组件保留各自的版权与许可。安装目录中的 `licenses` 保存许可文本，`runtime/LICENSE.txt` 包含 CPython 的许可和随附组件声明。安装器动态加载独立的库文件。

| 组件 | 版本或位置 | 许可与来源 |
|---|---|---|
| CPython | 安装版运行时 | [Python Software Foundation License 和随附许可](https://docs.python.org/3/license.html) |
| Qt Core、Gui、Widgets、SVG、插件与翻译 | 6.12.1 | [Qt](https://www.qt.io/development/open-source-lgpl-obligations) · LGPL v3 |
| PySide6 Essentials、Shiboken6 | 6.12.1 | [Qt for Python](https://doc.qt.io/qtforpython-6/licenses.html) · LGPL v3 |
| PyYAML | 6.0.5 | [MIT](https://github.com/yaml/pyyaml) |
| psutil | 7.2.2 | [BSD 3-Clause](https://github.com/giampaolo/psutil) |
| openpyxl | 3.1.5 | [MIT](https://openpyxl.readthedocs.io/) |
| et_xmlfile | 2.0.0 | [MIT 和随附的 Python 许可](https://pypi.org/project/et-xmlfile/) |

Windows C++ 运行库随 Python 与 Qt 发行文件提供，相关权利归 Microsoft 所有。外部模型、各家命令行工具和游戏引擎没有打进安装包，使用者自行取得相应服务或软件的使用权。

## Qt 动态库与源码

本版本使用 The Qt Company Ltd. 及其贡献者发布的未修改的 Qt、PySide6 和 Shiboken6 动态库，采用 [GNU LGPL v3](licenses/lgpl-3.0.txt) 及其引用的 [GNU GPL v3](licenses/gpl-3.0.txt) 条款。允许为修改、调试这些库进行逆向工程。退出工作台和调度后，可在安装目录的 `runtime/Lib/site-packages/PySide6` 和 `shiboken6` 中替换为自行构建的兼容版本。也可以在源码版的虚拟环境中替换。请自行保留修改副本，安装器检测到本地改动时会暂停升级。

[同版本发布页](https://github.com/kenboot/game-loop-studio/releases/tag/v0.2.0) 的 `Qt-6.12.1-sources.zip` 单独提供对应源代码及其构建文件，运行工作台无需下载。也可从 Qt 官方获取以下上游归档。

- [qtbase](https://download.qt.io/archive/qt/6.12/6.12.1/submodules/qtbase-everywhere-src-6.12.1.tar.xz) · [qtsvg](https://download.qt.io/archive/qt/6.12/6.12.1/submodules/qtsvg-everywhere-src-6.12.1.tar.xz) · [qtimageformats](https://download.qt.io/archive/qt/6.12/6.12.1/submodules/qtimageformats-everywhere-src-6.12.1.tar.xz) · [qttranslations](https://download.qt.io/archive/qt/6.12/6.12.1/submodules/qttranslations-everywhere-src-6.12.1.tar.xz)
- [pyside-setup，含 Shiboken](https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-6.12.1-src/pyside-setup-everywhere-src-6.12.1.tar.xz)

Qt 第三方组件的版权声明和许可请一并参阅源码归档中的 `LICENSES`、各模块的 `src/3rdparty` 和安装目录的 `licenses`。

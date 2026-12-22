"""设置 → 调度 → 工人适配器：看清每种 AI 命令行工具是否已安装、怎么接入，导入别人分享的适配器或自己写一个。"""
from pathlib import Path

from PySide6.QtCore import QUrl,Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog,QLabel,QMessageBox

from . import adapters
from .assignments import CHATGPT_API
from .runner import launch_prefix
from .widgets import breakable,button,fill,table

TEMPLATE = """# 工人适配器模板：复制后改成你的工具。保存在这个文件夹，回到工作台点「重新读取」。
# 写法说明：使用指南 →「工人适配器」。不确定的项可以先删掉，再用「账号与连接 → 测试连接」验证。
id: mytool                      # 小写字母开头，只用字母、数字、- 和 _
name: 我的 AI 命令行
status: community               # verified 已验证 / documented 按文档 / community 社区
about: 一句话说明它擅长什么、用什么账号
install: 怎么安装，例如 npm install -g 某个包
default_tags: [produce, review] # 新工人默认的能力：produce 制作 / review 复核 / verify 脚本校验
detect:
  commands: [mytool]            # 在 PATH 里找的命令名（npm 装的 .cmd 也能自动找到真正入口）
  paths: []                     # 或直接写可执行文件路径，可用 %APPDATA% 等环境变量和 * 通配
run:
  args: [-p]                    # 非交互运行需要的参数；可用 {prompt_ref} {prompt_file} {result_file} {schema_text} 等占位符
  prompt: stdin                 # stdin 从标准输入读提示词；file 把提示词写成文件；arg 直接作为参数（太长会失败）
  model: [--model, '{model}']   # 工人设置里填了模型时追加
  read_only: []                 # 只读复核阶段追加的参数
  writable: []                  # 需要改文件的阶段追加的参数
output:
  format: text                  # json / stream-json / text：工作台会在输出里找带 verdict 的 JSON
  verdict: [result]             # json 输出时，结论所在字段（按顺序尝试）
accounts:
  kinds: [api_key]              # 支持的账号方式：oauth（独立登录文件夹）/ api_key
  api_key_env: MYTOOL_API_KEY   # API Key 用哪个环境变量传给工具
errors:
  quota: ['429', 'rate limit']  # 出现这些字样时判断为额度用完或限流
  auth: ['401', 'unauthorized'] # 出现这些字样时判断为需要登录
"""


def build(panel, window):
    page = panel.page("调度","工人配置","工人适配器")
    intro = QLabel("每种 AI 命令行工具由一个适配器接入：说明去哪找程序、怎么交代任务、怎么读回结论、怎么登录和换账号。"
                   "Codex、Antigravity、Kimi Code 与本地脚本是内置的；其他工具来自适配器文件，可以导入别人分享的，也可以照模板自己写。")
    intro.setWordWrap(True)
    intro.setObjectName("muted")
    page.addWidget(intro)
    grid = table(["工具","来源","本机","可信程度","文件"],"还没有适配器")
    page.addWidget(grid,1)
    detail = QLabel()
    detail.setWordWrap(True)
    detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    page.addWidget(detail)
    problems = QLabel()
    problems.setObjectName("error")
    problems.setWordWrap(True)
    page.addWidget(problems)
    folder = adapters.user_dir(window.home)

    def program(adapter):
        return launch_prefix(CHATGPT_API) if adapter["id"]==CHATGPT_API else adapters.prefix(adapter)

    def refresh(*_,reload=False):
        found = adapters.load(window.home,refresh=reload)
        rows = []
        for aid,a in sorted(found.items(),key=lambda kv:kv[1]["name"].lower()):
            exe = program(a)
            rows.append((aid,(a["name"],a["origin"],"已安装" if exe else "未安装",adapters.describe(a).split("，")[0],
                              Path(a["source"]).name)))
        fill(grid,rows)
        broken = adapters.problems(window.home)
        problems.setText("\n\n".join(f"✗ {path.name} 没有加载：{text}" for path,text in broken))
        problems.setVisible(bool(broken))
        show()
        return f"已读取 {len(rows)} 个适配器" + (f"，{len(broken)} 个文件有问题" if broken else "")

    def show():
        row = grid.currentRow()
        key = grid.item(row,0).data(Qt.ItemDataRole.UserRole) if row>=0 and grid.item(row,0) else None
        a = adapters.load(window.home).get(key)
        if not a:
            detail.setText("")
            return
        exe = program(a)
        accounts = a["accounts"]
        detail.setText("\n".join(filter(None,[
            a["about"],
            f"本机：{breakable(' '.join(exe)) if exe else '未找到。' + (a['install'] or '')}",
            f"可信程度：{adapters.describe(a)}",
            f"账号方式：{'、'.join({'oauth':'独立登录','api_key':'API Key'}[k] for k in accounts['kinds']) or '本机默认登录'}"
            + (f"（API Key 环境变量 {accounts['api_key_env']}）" if accounts["api_key_env"] else ""),
            f"官网：{breakable(a['homepage'])}" if a["homepage"] else "",
            f"文件：{breakable(a['source'])}"])))

    def import_files():
        paths,_ = QFileDialog.getOpenFileNames(window,"导入工人适配器","","适配器 (*.yaml *.yml *.zip)")
        if not paths:
            return None
        added,errors = adapters.import_files(window.home,paths)
        refresh()
        if errors:
            QMessageBox.warning(window,"部分适配器没有导入","\n\n".join(errors))
        return ("已导入：" + "、".join(added)) if added else "没有导入任何适配器"

    def open_folder():
        folder.mkdir(parents=True,exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
        return None

    def new_template():
        folder.mkdir(parents=True,exist_ok=True)
        target = folder/"mytool.yaml"
        n = 2
        while target.exists():
            target = folder/f"mytool-{n}.yaml"
            n += 1
        target.write_text(TEMPLATE.replace("id: mytool",f"id: {target.stem}"),"utf-8")
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
        return f"已在适配器文件夹新建 {target.name}，改好后点「重新读取」"

    def add_worker():
        row = grid.currentRow()
        key = grid.item(row,0).data(Qt.ItemDataRole.UserRole) if row>=0 and grid.item(row,0) else None
        from .worker_ui import new_worker
        return new_worker(window,key)

    grid.itemSelectionChanged.connect(show)
    from PySide6.QtWidgets import QWidget
    from .widgets import FlowLayout
    actions = QWidget()
    flow = FlowLayout(actions,spacing=8)
    for b in (button("用选中的工具新增工人",window.do(add_worker),True),button("导入适配器…",window.do(import_files)),
              button("新建适配器（模板）",window.do(new_template)),button("打开适配器文件夹",window.do(open_folder)),
              button("重新读取",window.do(lambda:refresh(reload=True)))):
        flow.addWidget(b)
    page.addWidget(actions)
    refresh()
    window.adapter_grid = grid
    return refresh

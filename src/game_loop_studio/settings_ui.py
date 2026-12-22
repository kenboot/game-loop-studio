import json
from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QSizePolicy,QCheckBox,QComboBox,QFormLayout,QHeaderView,QLabel,QSpinBox,QSplitter,
    QFrame,QScrollArea,QStackedWidget,QTreeWidget,QTreeWidgetItem,QVBoxLayout,QWidget)

from . import adapters,flows,motion,store
from .assignments import BACKENDS,assignment_text,availability,is_review,review_order,review_rank
from .store import set_setting as put
from .nav import EXPERT,expert_mode
from .scheduler import worker_roster
from .widgets import STATUS,bar,button,fill,heading,selected,table
from .worker_ui import edit_worker


class SettingsPanel(QWidget):
    def __init__(self,window):
        super().__init__()
        self.w=window
        self.tree=QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setIndentation(14)
        self.tree.setObjectName("settingsNav")
        self.tree.setMinimumWidth(175)
        self.tree.setMaximumWidth(252)
        self.stack=QStackedWidget()
        self.pages={}
        self.parents={}
        self.crumb=QLabel()
        self.crumb.setObjectName("muted")
        right=QWidget()
        form=QVBoxLayout(right)
        form.setContentsMargins(18,5,8,0)
        form.addWidget(self.crumb)
        scroll=QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.stack)
        form.addWidget(scroll,1)
        split=QSplitter()
        split.addWidget(self.tree)
        split.addWidget(right)
        split.setStretchFactor(1,1)
        split.setSizes([208,870])
        root=QVBoxLayout(self)
        root.setContentsMargins(0,0,0,0)
        root.addWidget(split)
        w=self.w
        model=self.page("调度","工人配置","模型与思考")
        w.profiles=table(["工人","配置模型","配置强度","实测模型","实测强度"])
        w.profiles.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        w.profiles.cellDoubleClicked.connect(lambda *_:w.do(w.edit_model_profile)())
        model.addWidget(w.profiles,1)
        model.addLayout(bar(button("修改选中工人的模型与强度",w.do(w.edit_model_profile),True),None))
        self.worker_panels={}
        for section in ("身份与能力","派单与并发","额度与冷却"):
            page=self.page("调度","工人配置",section)
            combo,summary=QComboBox(),QLabel()
            summary.setWordWrap(True)
            self.worker_panels[section]=(combo,summary)
            page.addLayout(bar(QLabel("工人"),combo,None))
            page.addWidget(summary)
            combo.currentIndexChanged.connect(lambda _,key=section:self.show_worker(key))
            edit=button("修改"+section,w.do(lambda key=section:self.edit_limits(key)),True)
            page.addLayout(bar(edit,button("新增工人",w.do(self.add_worker)),None) if section=="身份与能力" else bar(edit,None))
            page.addStretch()
        from . import adapter_ui
        adapter_ui.build(self,w)
        review=self.page("调度","阶段分工","验收指派")
        self.stage=QComboBox()
        self.primary=QComboBox()
        self.backup=QComboBox()
        fields=QFormLayout()
        for name,widget in (("验收阶段",self.stage),("首选工人",self.primary),("备选工人",self.backup)):
            fields.addRow(name,widget)
        review.addLayout(fields)
        self.apply_review=button("保存验收指派",w.do(self.save_review),True)
        self.reset_button=button("恢复流程默认",w.do(self.reset_review))
        review.addLayout(bar(self.apply_review,self.reset_button,None))
        self.review_policy=QLabel()
        self.review_policy.setWordWrap(True)
        review.addWidget(self.review_policy)
        self.review_status=table(["顺位","工人","额度组","当前状态"])
        self.review_status.setMaximumHeight(148)
        self.review_status.setMinimumHeight(112)
        review.addWidget(self.review_status)
        self.recent=QLabel()
        self.recent.setWordWrap(True)
        self.recent.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        review.addWidget(self.recent)
        self.review_history=table(["工作项","实际工人","验收结果","时间"])
        for grid in (self.review_history,self.review_status):
            header=grid.horizontalHeader()
            header.setStretchLastSection(False)
            header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft|Qt.AlignmentFlag.AlignVCenter)
            header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        review.addWidget(self.review_history,1)
        self.reason=QLabel()
        self.reason.setWordWrap(True)
        self.reason.setTextFormat(Qt.TextFormat.PlainText)
        self.reason.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        review.addWidget(self.reason)
        self.trace_rows={}
        self.review_history.itemSelectionChanged.connect(self.show_reason)
        self.stage.currentIndexChanged.connect(self.load_review)
        self.primary.currentIndexChanged.connect(self.filter_backup)
        for local in (False,True):
            layout=self.page("汇报","定时生成","当前任务组周期" if local else "全局默认周期")
            value=QSpinBox()
            value.setRange(0,525600)
            value.setSuffix(" 分钟")
            value.setSpecialValueText("关闭定时汇报")
            if local:
                w.interval=value
                w.inherit=QCheckBox("沿用全局默认周期")
                w.inherit.toggled.connect(value.setDisabled)
                layout.addWidget(w.inherit)
            else:
                w.global_interval=value
            layout.addLayout(bar(value,None))
            layout.addLayout(bar(button("保存周期",w.do(lambda scope=local:self.save_interval(scope)),True),None))
            layout.addStretch()
        call=self.page("调度","人工介入","集中处理")
        from .diagnosis import DEFAULT_BATCH,DEFAULT_WAIT,setting
        explain=QLabel("需要你的事项先积累起来，自动流程继续推进其他工作。满足任一条件时才提醒你一次，"
                       "然后用「开始集中处理」一口气处理完：攒够下面的件数、最早一项等满下面的时长，"
                       "或者自动流程已经没有能自行推进的工作。")
        explain.setWordWrap(True)
        call.addWidget(explain)
        w.batch_size=QSpinBox()
        w.batch_size.setRange(1,999)
        w.batch_size.setSuffix(" 项")
        w.batch_size.setValue(setting(w.db,"human_batch_size",DEFAULT_BATCH))
        w.batch_wait=QSpinBox()
        w.batch_wait.setRange(0,10080)
        w.batch_wait.setSuffix(" 分钟")
        w.batch_wait.setSpecialValueText("不按时长提醒")
        w.batch_wait.setValue(setting(w.db,"human_max_wait_minutes",DEFAULT_WAIT))
        fields=QFormLayout()
        fields.addRow("攒够多少项提醒",w.batch_size)
        fields.addRow("最早一项最多等待",w.batch_wait)
        call.addLayout(fields)
        def save_call():
            put(w.db,"human_batch_size",w.batch_size.value())
            put(w.db,"human_max_wait_minutes",w.batch_wait.value())
            w.call_ready.clear()
            return f"集中处理：攒够 {w.batch_size.value()} 项" + (f"或最早一项等满 {w.batch_wait.value()} 分钟" if w.batch_wait.value() else "") + "时提醒你"
        call.addLayout(bar(button("保存集中处理设置",w.do(save_call),True),None))
        call.addStretch()
        from . import appearance_ui
        appearance_ui.build(self,w)
        from . import assistant_ui
        assistant_ui.build_settings(self,w)
        wizard=self.page("应用","外观","首次使用向导")
        hint=QLabel("一步步检查运行环境、接入并测试模型工人、建好第一个任务组。换电脑或重装后可以再走一遍。")
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        wizard.addWidget(hint)
        from . import setup_ui
        wizard.addLayout(bar(button("打开首次使用向导",lambda:setup_ui.run(w),True),None))
        wizard.addStretch()
        launch=self.page("应用","运行行为","启动检查")
        w.preflight_on=QCheckBox("开始派单前检查工作区、磁盘和工人环境")
        launch.addWidget(w.preflight_on)
        w.preflight_on.toggled.connect(lambda on:(put(w.db,"preflight",int(on)),
            w.notice("已保存：开始派单前" + ("会先检查环境" if on else "不再检查环境"),3000)))
        launch.addStretch()
        simple=self.page("应用","运行行为","专家页面")
        w.expert_on=QCheckBox("显示专家页面："+"、".join(EXPERT))
        w.expert_on.setChecked(expert_mode(w.db))
        simple.addWidget(w.expert_on)
        hint=QLabel("只交需求、收结果时可以关掉，侧栏保留交付页面、任务板、工作汇报、设置和使用指南。人工签收演练请保持开启。")
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        simple.addWidget(hint)
        def save_expert(on):
            put(w.db,"expert_mode",int(on))
            if getattr(w,"nav",None) is not None:
                w.nav.show_expert(on)
            w.notice("已显示专家页面" if on else "已隐藏专家页面",3000)
        w.expert_on.toggled.connect(save_expert)
        simple.addStretch()
        look=self.page("应用","运行行为","界面动效")
        w.motion_on=QCheckBox("启用界面动效：页面淡入、数字滚动、状态呼吸灯、行变化闪烁和提示气泡")
        w.motion_on.setChecked(motion.enabled())
        look.addWidget(w.motion_on)
        hint=QLabel("动效只负责过渡，不影响数据刷新。远程桌面或低配机器上可以关闭。")
        hint.setObjectName("muted")
        look.addWidget(hint)
        def save_motion():
            put(w.db,"ui_motion",int(w.motion_on.isChecked()))
            motion.set_enabled(w.motion_on.isChecked())
            return "已开启界面动效" if w.motion_on.isChecked() else "已关闭界面动效"
        w.motion_on.toggled.connect(lambda *_:w.notice(save_motion(),3000))
        look.addStretch()
        from . import updates
        from . import version
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        channel=self.page("应用","运行行为","版本更新")
        channel.addWidget(QLabel(f"Game Loop Studio  {version()}"))
        w.release_check_on=QCheckBox("启动时从 GitHub 检查新版本（每天最多一次）")
        configured=updates.setting(w.db,updates.URL)
        w.release_check_on.setChecked(configured==updates.OFFICIAL_URL)
        channel.addWidget(w.release_check_on)
        hint=QLabel("默认关闭。勾选后从下次启动起请求公开的版本清单，只提示新版本，不自动下载或安装。"
                    "更新前请退出工作台并备份数据。")
        if configured and configured!=updates.OFFICIAL_URL:
            w.release_check_on.setEnabled(False)
            hint.setText("当前已配置自定义更新地址，工作台将保留此设置。")
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        channel.addWidget(hint)
        def save_updates(on):
            updates.enable_official(w.db,on)
            w.notice("已开启版本检查，下次启动生效" if on else "已关闭版本检查",3000)
        w.release_check_on.toggled.connect(save_updates)
        channel.addLayout(bar(button("在浏览器打开 GitHub 发布页",
            lambda:QDesktopServices.openUrl(QUrl(updates.RELEASES+"/latest"))),None))
        channel.addStretch()
        exe=self.page("应用","运行行为","启动程序")
        from .launcher import EXE_NAME,ROOT
        info=QLabel(f"仓库根目录的「{EXE_NAME}」双击即可打开工作台，不会留下命令行窗口。首次运行 start.cmd 时会自动生成；"
                    "运行环境缺失或启动失败时，它会改为运行 start.cmd 显示安装进度和错误。")
        info.setWordWrap(True)
        exe.addWidget(info)
        state=QLabel()
        state.setObjectName("muted")
        state.setWordWrap(True)
        exe.addWidget(state)
        def show_exe():
            target=ROOT/EXE_NAME
            state.setText(f"已生成：{target}" if target.is_file() else f"尚未生成，将保存到 {target}")
        def make(desktop):
            from .launcher import build,desktop_shortcut
            target=build()
            show_exe()
            return f"已生成 {target.name}"+(f"，并创建桌面快捷方式 {desktop_shortcut(target)}" if desktop else "")
        from .launcher import installed
        if installed():
            info.setText("这是安装版：从开始菜单或桌面的 Game Loop Studio 快捷方式启动；卸载请在 Windows「设置 → 应用」中进行。")
            state.setText("")
        else:
            exe.addLayout(bar(button("重新生成启动程序",w.do(lambda:make(False))),
                              button("生成并创建桌面快捷方式",w.do(lambda:make(True)),True),None))
            show_exe()
        exe.addStretch()
        from . import tray
        close=self.page("应用","运行行为","关闭与后台")
        about=QLabel("工作台在系统托盘常驻一个图标：悬停看派单状态，单击打开窗口，右键可以暂停 / 继续派单或安全退出。"
                     "有事要你处理、任务书规划完成或后台意外停止时，窗口收起也会弹出系统通知。")
        about.setWordWrap(True)
        about.setObjectName("muted")
        close.addWidget(about)
        heading_=QLabel("关闭窗口时")
        heading_.setObjectName("section")
        close.addWidget(heading_)
        w.close_mode=QComboBox()
        for key,text in tray.CLOSE_MODES:
            w.close_mode.addItem(text,key)
        w.close_mode.currentIndexChanged.connect(lambda *_:w.notice("已保存："+w.set_close_mode(w.close_mode.currentData()),3000))
        close.addLayout(bar(w.close_mode,None))
        if not w.tray_ui.available:
            missing=QLabel("这台电脑当前没有可用的系统托盘，关闭窗口会直接退出。")
            missing.setObjectName("muted")
            close.addWidget(missing)
        start_heading=QLabel("开机时")
        start_heading.setObjectName("section")
        close.addWidget(start_heading)
        w.autostart=QCheckBox("登录 Windows 后自动启动，收在托盘")
        resume=QCheckBox("登录启动时恢复已开启任务组的派单")
        resume.setChecked(tray.resume_on_login(w.db))
        resume.setToolTip("保持所有已暂停组的状态。取消勾选后，登录只会打开工作台。")
        resume.toggled.connect(lambda on:put(w.db,"resume_on_login",int(on)))
        start_note=QLabel()
        start_note.setObjectName("muted")
        start_note.setWordWrap(True)
        def show_autostart():
            on,note=tray.autostart_state(w.home)
            w.autostart.blockSignals(True)
            w.autostart.setChecked(on)
            w.autostart.blockSignals(False)
            w.autostart.setEnabled(tray.autostart_supported())
            resume.setEnabled(on and tray.autostart_supported())
            start_note.setText(note)
        def change_autostart(on):
            try:
                w.notice(tray.set_autostart(w.home,on),4000)
            except (OSError,ValueError) as exc:
                w.error(str(exc))
            show_autostart()
        w.autostart.toggled.connect(change_autostart)
        close.addWidget(w.autostart)
        close.addWidget(start_note)
        close.addWidget(resume)
        show_autostart()
        close.addStretch()
        from . import cleanup_ui
        imports=self.page("项目与任务组","数据管理","导入与同步")
        from . import group_settings_ui
        sections=(("任务组",(("任务组设定",lambda:group_settings_ui.edit(w)),("新建任务组",w.new_group),("新建项目",w.create_project),("导入流程包为任务组",w.import_flow),
                              ("重命名当前任务组",w.rename_group),("删除当前任务组",w.delete_group))),
                  ("任务",(("导入任务书文件",w.import_json),("同步当前任务组清单",w.import_art),
                           ("任务书写法与示例",w.import_guide),("加载本地演练",w.import_demo))),
                  ("交付与存储",(("生成当前任务组交付报告",lambda:cleanup_ui.show_handoff(w)),
                                 ("清理磁盘空间",lambda:cleanup_ui.run(w)))))
        for name,actions in sections:
            label=QLabel(name)
            label.setObjectName("section")
            imports.addWidget(label)
            from .widgets import FlowLayout
            row=QWidget()
            flow=FlowLayout(row,spacing=8)
            for title,action in actions:
                flow.addWidget(button(title,w.do(action)))
            imports.addWidget(row)
        imports.addStretch()
        self.tree.currentItemChanged.connect(self.navigate)
        self.tree.expandAll()
        self.tree.setCurrentItem(self.pages["验收指派"])

    def page(self,group,section,title):
        parent=self.tree.invisibleRootItem()
        for depth,key in enumerate(((group,),(group,section))):
            if key not in self.parents:
                self.parents[key]=QTreeWidgetItem(parent,[key[-1]])
            parent=self.parents[key]
        leaf=QTreeWidgetItem(parent,[title])
        page=QWidget()
        layout=QVBoxLayout(page)
        layout.setContentsMargins(0,6,0,0)
        layout.setSpacing(12)
        layout.addWidget(heading(title))
        index=self.stack.addWidget(page)
        leaf.setData(0,Qt.ItemDataRole.UserRole,index)
        self.pages[title]=leaf
        return layout

    def navigate(self,item,*_):
        if not item:
            return
        if item.childCount():
            self.tree.setCurrentItem(item.child(0))
            return
        index=item.data(0,Qt.ItemDataRole.UserRole)
        # A stacked widget is as wide as its widest page; only the page on show should count.
        for n in range(self.stack.count()):
            page=self.stack.widget(n)
            page.setSizePolicy(QSizePolicy.Policy.Preferred if n==index else QSizePolicy.Policy.Ignored,
                               QSizePolicy.Policy.Preferred if n==index else QSizePolicy.Policy.Ignored)
        self.stack.setCurrentIndex(index)
        self.stack.adjustSize()
        self.crumb.setText("设置   /   "+item.parent().parent().text(0)+"   /   "+item.parent().text(0))

    def load_project(self):
        w=self.w
        current=self.stage.currentData()
        self.stage.blockSignals(True)
        self.stage.clear()
        for stage in flows.project_flow(w.db,w.pid)["stages"]:
            if is_review(stage):
                self.stage.addItem(stage["name"],stage["id"])
        self.stage.setCurrentIndex(max(0,self.stage.findData(current)))
        self.stage.blockSignals(False)
        self.load_review()
        self.load_workers()

    def load_workers(self):
        roster=worker_roster(self.w.db)
        for section,(combo,_) in self.worker_panels.items():
            old=combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            for w in roster:
                combo.addItem(w["name"],w["id"])
            combo.setCurrentIndex(max(0,combo.findData(old)))
            combo.blockSignals(False)
            self.show_worker(section)

    def show_worker(self,section):
        combo,label=self.worker_panels[section]
        w=self.w.db.execute("SELECT * FROM workers WHERE id=?",(combo.currentData(),)).fetchone()
        if not w:
            label.clear()
            return
        if section=="身份与能力":
            label.setText(f"后端　{BACKENDS.get(w['backend'],w['backend'])}\n能力　{', '.join(json.loads(w['tags']))}\n程序位置　{w['executable'] or '自动查找'}")
        elif section=="派单与并发":
            label.setText(f"角色　{STATUS.get(w['role'],w['role'])}\n优先级　{w['priority']}\n最大并发　{w['capacity']}\n资源锁　{', '.join(json.loads(w['locks'])) or '无'}")
        else:
            label.setText(f"额度组　{w['quota_group'] or w['name']}\n每日上限　{w['daily_cap'] or '不限'}\n限流冷却范围　{'同一额度组' if w['cooldown_scope']=='GROUP' else '当前工人'}")

    def edit_limits(self,section):
        w=self.w
        combo,_=self.worker_panels[section]
        data=w.db.execute("SELECT * FROM workers WHERE id=?",(combo.currentData(),)).fetchone()
        if data:
            message=edit_worker(w,w.db,data,section)
            self.load_project()
            return message

    def add_worker(self):
        from .worker_ui import new_worker
        message=new_worker(self.w)
        self.load_project()
        return message

    def save_interval(self,local):
        w=self.w
        minutes=(None if w.inherit.isChecked() else w.interval.value()) if local else w.global_interval.value()
        store.set_interval(w.db,w.pid if local else None,minutes)
        scope="当前任务组" if local else "全局默认"
        if minutes is None:
            return "当前任务组改为沿用全局默认周期，倒计时已重算"
        return f"{scope}定时汇报已关闭，可随时手动生成" if minutes==0 else f"{scope}汇报周期已设为 {minutes} 分钟，倒计时已重算"

    def selected_stage(self):
        return next((s for s in flows.project_flow(self.w.db,self.w.pid)["stages"] if s["id"]==self.stage.currentData()),{}) if self.w.pid else {}

    def load_review(self,*_):
        stage=self.selected_stage()
        self.primary.blockSignals(True)
        self.primary.clear()
        self.backup.clear()
        self.backup.addItem("不启用备选",None)
        order=review_order(stage)
        roster=worker_roster(self.w.db)
        eligible=[w for w in roster if stage and w["backend"]!="script"
                  and not adapters.stage_problem(adapters.get(w["backend"]),stage)
                  and set(stage.get("required_capabilities",[])).issubset(json.loads(w["tags"]))]
        self.allowed_workers=eligible
        for combo in (self.primary,self.backup):
            for backend in dict.fromkeys(w["backend"] for w in eligible):
                group=[w for w in eligible if w["backend"]==backend]
                combo.addItem(group[0]["name"] if len(group)==1 else BACKENDS.get(backend,backend)+"（按工人优先级）",backend)
                if len(group)>1 or any(w["id"] in order for w in group):
                    for w in group:
                        combo.addItem(w["name"],w["id"])
        self.primary.setCurrentIndex(max(0,self.primary.findData(order[0])) if order else 0)
        self.backup.setCurrentIndex(max(0,self.backup.findData(order[1])) if len(order)>1 else 0)
        self.primary.blockSignals(False)
        self.filter_backup()
        self.apply_review.setEnabled(bool(eligible))
        self.reset_button.setEnabled(bool(stage))
        self.refresh_status()

    def filter_backup(self,*_):
        primary=self.primary.currentData()
        members=lambda choice:{w["id"] for w in self.allowed_workers if choice in (w["id"],w["backend"])}
        first=members(primary)
        for i in range(1,self.backup.count()):
            self.backup.model().item(i).setEnabled(not (first & members(self.backup.itemData(i))))
        if first & members(self.backup.currentData()):
            self.backup.setCurrentIndex(0)

    def refresh_status(self):
        stage=self.selected_stage()
        roster=worker_roster(self.w.db)
        order=review_order(stage)
        note="。首选不可用时留在验收队列。" if len(order)==1 else "。首选不可用时，按顺位尝试备选。" if order else "。"
        self.review_policy.setText("已生效　"+assignment_text(stage,roster)+note if stage else "当前任务组没有模型验收阶段。")
        candidates=[]
        for w in roster:
            rank=review_rank(stage,w)
            if rank is not None:
                reason = availability(w) or adapters.stage_problem(adapters.get(w["backend"]),stage)
                if not reason:
                    reason = "可接单" if set(stage.get("required_capabilities",[])).issubset(json.loads(w["tags"])) else "缺少验收能力"
                candidates.append((rank,w["id"],("首选" if rank==0 else "备选",w["name"],w["quota_group"],reason)))
        fill(self.review_status,[(i,row) for _,i,row in sorted(candidates)])
        rows=self.w.db.execute("""SELECT w.name,r.status,r.verdict,r.assignment,i.external_id,r.summary,r.started,r.id FROM stage_runs r
            JOIN workers w ON w.id=r.worker JOIN work_items i ON i.id=r.item WHERE i.project=? AND r.stage=?
            ORDER BY r.id DESC LIMIT 12""",(self.w.pid,self.stage.currentData())).fetchall()
        self.trace_rows={r["id"]:r for r in rows}
        fill(self.review_history,[(r["id"],(r["external_id"],r["name"],STATUS.get(r["verdict"] or r["status"],r["status"]),
            datetime.fromtimestamp(r["started"]).strftime("%m-%d %H:%M"))) for r in rows])
        for i,r in enumerate(rows):
            self.review_history.item(i,2).setToolTip((r["assignment"]+"\n"+r["summary"]).strip())
        self.recent.setText("最近实际验收" if rows else "暂无该阶段的验收记录。")
        self.show_reason()

    def show_reason(self):
        row=self.trace_rows.get(selected(self.review_history))
        self.reason.setVisible(bool(row))
        if row:
            note=row["assignment"] or "实际工人　"+row["name"]
            summary=row["summary"] or "正在等待本轮回件。"
            self.reason.setText(note+"\n"+summary[:135]+("…" if len(summary)>135 else ""))
            self.reason.setToolTip(note+"\n"+summary)

    def save_review(self):
        stage=self.selected_stage()
        values=[x for x in (self.primary.currentData(),self.backup.currentData()) if x is not None]
        if not stage or not values:
            raise ValueError("请选择验收阶段和首选工人")
        with store.transaction(self.w.db):
            roster=worker_roster(self.w.db)
            seen=set()
            for choice in values:
                matches={w["id"] for w in roster if choice in (w["id"],w["backend"]) and w["backend"]!="script" and
                         set(stage.get("required_capabilities",[])).issubset(json.loads(w["tags"]))}
                if not matches or seen & matches:
                    raise ValueError("请为各顺位选择不同的、具备本阶段验收能力的工人")
                seen.update(matches)
            self.w.db.execute("INSERT OR REPLACE INTO review_assignments VALUES(?,?,?)",(self.w.pid,stage["id"],json.dumps(values)))
            store.event(self.w.db,"REVIEW_POLICY",stage["name"]+" 已更新验收工人，下次领单生效",self.w.pid)
        self.changed()

    def reset_review(self):
        with store.transaction(self.w.db):
            self.w.db.execute("DELETE FROM review_assignments WHERE project=? AND stage=?",(self.w.pid,self.stage.currentData()))
            store.event(self.w.db,"REVIEW_POLICY","已恢复流程默认验收指派",self.w.pid)
        self.changed()

    def changed(self):
        self.load_review()
        self.w.designer.sync_assignments()
        self.w.notice("验收指派已保存，下次领单生效")

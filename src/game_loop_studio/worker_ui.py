import json
from PySide6.QtWidgets import QCheckBox,QComboBox,QDoubleSpinBox,QDialog,QDialogButtonBox,QFormLayout,QLabel,QLineEdit,QSpinBox,QTabWidget,QVBoxLayout,QWidget

from .store import event, transaction
from .workflow import encode
from .assignments import CHATGPT_API
from .model_profiles import AGY_LEVELS,LEVELS,agy_variant,catalog,default_model_label,latest_receipt,model_args


class ProfileFields(QWidget):
    def __init__(self):
        super().__init__()
        self.backend=""
        self.choices={}
        self.model=QComboBox()
        self.model.setEditable(True)
        self.model.lineEdit().setPlaceholderText("跟随客户端，或填写模型 ID")
        self.level=QComboBox()
        form=QFormLayout(self)
        form.setContentsMargins(0,0,0,0)
        form.addRow("主模型",self.model)
        form.addRow("思考强度",self.level)
        self.model.currentTextChanged.connect(self.set_levels)

    def setup(self,backend,model="",effort=""):
        self.backend=backend
        self.choices=catalog(backend) if backend!="script" else {}
        self.setVisible(backend!="script")
        self.model.blockSignals(True)
        self.model.clear()
        self.model.addItem(default_model_label(backend))
        self.model.addItems(self.choices.keys())
        if backend=="agy":
            base,variant=agy_variant(model)
            if base in self.choices and variant:
                model,effort=base,effort or variant
        self.model.setCurrentText(model or default_model_label(backend))
        self.model.blockSignals(False)
        self.set_levels()
        self.level.setCurrentIndex(max(0,self.level.findData(effort)))
        self.set_levels()

    def set_levels(self,*_):
        previous=self.level.currentData()
        key=self.model.currentText().strip()
        available=self.choices.get(key,tuple(LEVELS) if self.backend=="codex" else tuple(LEVELS)[:-1])
        if self.backend=="kimi":
            available=()
        elif self.backend not in ("codex","agy"):
            from .adapters import get
            adapter=get(self.backend)
            available=tuple(adapter["run"]["efforts"]) if adapter and adapter["run"]["effort"] else ()
        self.level.clear()
        variant_required=self.backend=="agy" and key in AGY_LEVELS and bool(available)
        if not variant_required:
            self.level.addItem("跟随客户端","")
        for value in available:
            self.level.addItem(f"{LEVELS.get(value,value)} · {value}",value)
        index=self.level.findData(previous)
        if index<0 and variant_required:
            index=self.level.findData("high")
        self.level.setCurrentIndex(max(0,index))

    def values(self):
        if self.backend=="script":
            return {"model":"","effort":""}
        if self.backend not in ("codex","agy","kimi"):
            model=self.model.currentText().strip()
            return {"model":"" if model==default_model_label(self.backend) else model,"effort":self.level.currentData() or ""}
        model=self.model.currentText().strip()
        if model=="跟随客户端":
            model=""
        effort=self.level.currentData() or ""
        profile={"backend":self.backend,"model":model,"effort":effort}
        args=model_args(profile)
        return {"model":args[1] if model else "","effort":effort}


def edit_profile(parent,db,worker):
    dlg=QDialog(parent)
    dlg.setWindowTitle(worker["name"]+" · 调度模型设置")
    layout=QFormLayout(dlg)
    observed,effort=latest_receipt(db,worker["id"])
    layout.addRow("最近实测",QLabel(" · ".join(filter(None,(observed,effort))) or "等待首次模型回执"))
    fields=ProfileFields()
    fields.setup(worker["backend"],worker["model"],worker["effort"])
    layout.addRow(fields)
    layout.addRow(QLabel("保存后用于该工人下一次领取的任务。"))
    buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Save|QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dlg.accept)
    buttons.rejected.connect(dlg.reject)
    layout.addRow(buttons)
    if dlg.exec():
        values=fields.values()
        with transaction(db):
            db.execute("UPDATE workers SET model=?,effort=? WHERE id=?",(values["model"],values["effort"],worker["id"]))
            event(db,"WORKER","已更新调度模型与思考强度 · "+worker["name"])


def edit_worker(parent,db,worker,section=None):
    w = dict(worker) if worker else dict(name="",backend="script",role="PRIMARY",priority=100,capacity=1,
        daily_cap=0,model="",effort="",tags="[]",locks="[]",quota_group="",cooldown_scope="WORKER",executable="",
        price_in=0.0,price_out=0.0,price_cached=0.0)
    dlg = QDialog(parent)
    dlg.setWindowTitle("编辑工人" if worker else "新增工人")
    outer=QVBoxLayout(dlg)
    tabs=QTabWidget()
    outer.addWidget(tabs)
    groups={}
    for name in ("身份与能力","派单与并发","额度与冷却","模型与思考"):
        page=QWidget()
        groups[name]=QFormLayout(page)
        tabs.addTab(page,name)
    tabs.setCurrentIndex(list(groups).index(section) if section in groups else 0)
    dlg.resize(510,340)
    controls = {}
    for key,label in (("name","名称"),("backend","后端"),("role","派单角色"),
                      ("priority","优先级（小数值优先）"),("capacity","最大并发"),("tags","能力标签（逗号分隔）"),
                      ("locks","独占锁（逗号分隔）"),("quota_group","额度组"),("cooldown_scope","限流冷却范围"),
                      ("daily_cap","每日次数（0 为不限）"),("executable","程序路径（空白自动查找）"),
                      ("price_in","输入单价 / 百万 tokens"),("price_cached","缓存读取单价 / 百万 tokens"),
                      ("price_out","输出单价 / 百万 tokens")):
        choices = {"backend":[(name,key) for key,name,*_ in backend_choices()],
                   "role":[("主力","PRIMARY"),("备用","BACKUP"),("停用","DISABLED")],
                   "cooldown_scope":[("仅此工人","WORKER"),("相同额度组","GROUP")]}.get(key)
        if choices:
            widget = QComboBox()
            for title,val in choices:
                widget.addItem(title,val)
            widget.setCurrentIndex(widget.findData(w[key]))
        elif key.startswith("price_"):
            widget = QDoubleSpinBox()
            widget.setRange(0,100000)
            widget.setDecimals(3)
            widget.setSpecialValueText("只记 tokens")
            widget.setValue(float(w.get(key) or 0))
        elif key in ("priority","capacity","daily_cap"):
            widget = QSpinBox()
            widget.setRange(1 if key=="capacity" else 0,32 if key=="capacity" else 999999)
            widget.setValue(w[key])
        else:
            widget = QLineEdit(", ".join(json.loads(w[key])) if key in ("tags","locks") else w[key])
            widget.setMinimumWidth(270)
        controls[key] = widget
        scope=("派单与并发" if key in ("role","priority","capacity","locks") else
               "额度与冷却" if key in ("quota_group","cooldown_scope","daily_cap") or key.startswith("price_") else "身份与能力")
        groups[scope].addRow(label,widget)
    from .assignments import routed_only
    w.setdefault("routed_only",None)
    routed = QCheckBox("自动匹配时只接阶段分工指定的阶段")
    routed.setToolTip("勾选后，自动匹配只在阶段分工点名这名工人时考虑它。单独指定工人的工作项仍按该项指派和阶段能力要求派单。"
                      "Kimi Code 和 ChatGPT API 默认勾选。改动对所有任务组生效。")
    routed.setChecked(routed_only(w))
    groups["身份与能力"].addRow("派单范围",routed)
    w.setdefault("personal_tools",0)
    own_tools = QCheckBox("允许使用这台电脑的个人工具（MCP 服务、插件、记忆）")
    own_tools.setToolTip("默认不允许：工人只用读写文件和命令行，Codex 不加载个人配置，Claude Code 不加载个人 MCP。\n"
                         "个人工具不属于流程，无界面运行时常被拒绝，导致本轮没有结果。只有流程确实需要某个工具时再勾选。")
    own_tools.setChecked(bool(w["personal_tools"]))
    groups["身份与能力"].addRow("工具环境",own_tools)
    from . import capabilities
    gaps = []
    if worker:
        for record,line in zip(capabilities.limits(db).get(w["id"],[]),capabilities.describe(db,w["id"])):
            box = QCheckBox(line)
            box.setChecked(True)
            box.setToolTip("这名工人在运行中报告过做不到这件事。所有任务组里需要它的阶段，有别的工人能接时不再派给它。\n"
                           "取消勾选并保存即清除这条记录（例如换了能做到的模型之后）。")
            groups["身份与能力"].addRow("报告过做不到" if not gaps else "",box)
            gaps.append((record,box))
    controls["backend"].currentIndexChanged.connect(
        lambda:routed.setChecked(routed_only({"backend":controls["backend"].currentData(),"routed_only":None})) if not worker else None)
    profile=ProfileFields()
    profile.setup(w["backend"],w["model"],w["effort"])
    controls["backend"].currentIndexChanged.connect(lambda:profile.setup(controls["backend"].currentData()))
    groups["模型与思考"].addRow(profile)
    error = QLabel()
    error.setObjectName("error")
    error.setWordWrap(True)
    error.hide()
    outer.addWidget(error)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save|QDialogButtonBox.StandardButton.Cancel)
    def check():
        name = controls["name"].text().strip()
        problem = ("请填写工人名称" if not name else
                   f"已有名为「{name}」的工人，请换一个名称" if db.execute("SELECT 1 FROM workers WHERE name=? AND id!=?",
                                                                     (name,w.get("id",-1))).fetchone() else "")
        if problem:
            error.setText(problem)
            error.show()
            tabs.setCurrentIndex(0)
            controls["name"].setFocus()
            return
        dlg.accept()
    buttons.accepted.connect(check)
    buttons.rejected.connect(dlg.reject)
    outer.addWidget(buttons)
    if not dlg.exec():
        return
    values = {}
    for key,widget in controls.items():
        if isinstance(widget,QComboBox):
            values[key] = widget.currentData()
        elif isinstance(widget,(QSpinBox,QDoubleSpinBox)):
            values[key] = widget.value()
        else:
            text = widget.text().strip()
            values[key] = encode([s.strip() for s in text.split(",") if s.strip()]) if key in ("tags","locks") else text
    if not values["name"]:
        raise ValueError("请填写工人名称")
    if db.execute("SELECT 1 FROM workers WHERE name=? AND id!=?",(values["name"],w.get("id",-1))).fetchone():
        raise ValueError(f"已有名为「{values['name']}」的工人，请换一个名称")
    values.update(profile.values())
    values["routed_only"] = int(routed.isChecked())
    values["personal_tools"] = int(own_tools.isChecked())
    if worker and w["routed_only"] is None and bool(values["routed_only"])==routed_only(w):
        del values["routed_only"]          # unchanged: keep following the tool's default
    with transaction(db):
        cleared = [r for r,box in gaps if not box.isChecked()]
        for r in cleared:
            capabilities.forget(db,w["id"],r["capability"])
            event(db,"WORKER",f"已清除 {w['name']} 的能力记录：{capabilities.cannot(r['capability'])}")
        if worker:
            values={k:v for k,v in values.items() if v!=w[k]}
            if not values:
                return ("已清除 "+w["name"]+" 的能力记录") if cleared else None
            if "backend" in values:
                values["account"] = None
            db.execute("UPDATE workers SET "+",".join(k+"=?" for k in values)+" WHERE id=?",[*values.values(),w["id"]])
            wid = w["id"]
        else:
            wid = db.execute("INSERT INTO workers("+",".join(values)+") VALUES("+",".join("?" for _ in values)+")",list(values.values())).lastrowid
        if not worker or "backend" in values or "quota_group" in values:
            from .accounts import sync_blocks
            sync_blocks(db,db.execute("SELECT * FROM workers WHERE id=?",(wid,)).fetchone())
        name = values.get("name",w["name"])
        event(db,"WORKER","已更新工人 "+name if worker else "已新增工人 "+name)
    return ("已保存工人 " if worker else "已新增工人 ")+name



DEFAULT_TAGS = {"script":["verify"],"codex":["review"],"agy":["produce","review"],"kimi":["produce"]}
CAPABILITIES = (("produce","制作"),("review","复核"),("verify","脚本校验"))
BACKEND_ABOUT = {
    "script":"本地 Python 脚本，零额度，负责机械校验（文件、尺寸、格式等）。",
    "codex":"OpenAI Codex 命令行。适合复核、看图、读代码；可用 ChatGPT 会员或 API Key。",
    "agy":"Google Antigravity 命令行。适合制作与复核；可用 Google 账号或 Gemini API Key。",
    "kimi":"Kimi Code 命令行。默认只接「任务组设定 → 阶段分工」里点名它的阶段，可在工人设置里放开。",
}


def backend_choices():
    """[(id, name, about, installed?, note)] for every backend: the four built-ins, then every adapter."""
    from . import adapters
    from .assignments import BACKENDS
    from .runner import executable
    rows = []
    for key in ("codex","agy","kimi"):
        rows.append((key,BACKENDS[key],BACKEND_ABOUT[key],bool(executable(key,"")),"内置"))
    for adapter in sorted(adapters.load(adapters.current_home()).values(),key=lambda a:a["name"].lower()):
        about = adapter["about"]+(f"\n安装：{adapter['install']}" if adapter["install"] else "")
        program = executable(CHATGPT_API) if adapter["id"]==CHATGPT_API else adapters.prefix(adapter)
        rows.append((adapter["id"],adapter["name"],about,bool(program),adapters.describe(adapter)))
    rows.append(("script",BACKENDS["script"],BACKEND_ABOUT["script"],True,"内置"))
    return rows


def default_tags(backend):
    if backend in DEFAULT_TAGS:
        return DEFAULT_TAGS[backend]
    from .adapters import get
    adapter = get(backend)
    return adapter["default_tags"] if adapter else ["produce"]


def unique_name(db, backend):
    from .assignments import BACKENDS
    base = BACKENDS.get(backend,backend)
    taken = {r[0] for r in db.execute("SELECT name FROM workers")}
    if base not in taken:
        return base
    n = 2
    while f"{base} {n}" in taken:
        n += 1
    return f"{base} {n}"


class NewWorkerDialog(QDialog):
    """Add a worker in one place: backend, name, what it can do, which account it uses. Checked before closing."""

    def __init__(self, window, backend=None):
        from PySide6.QtWidgets import QCheckBox,QHBoxLayout,QPushButton,QRadioButton,QButtonGroup
        from .assignments import BACKENDS
        super().__init__(window)
        self.w = window
        self.db = window.db
        self.override = ""
        self.created = None
        self.setWindowTitle("新增工人")
        self.setMinimumWidth(600)
        box = QVBoxLayout(self)
        intro = QLabel("工人是真正干活的 AI 命令行工具。每种工具由一个「适配器」说明怎么启动、怎么交代任务、怎么读回结果；"
                       "清单里是内置后端和随程序提供的适配器，也可以在「设置 → 调度 → 工人适配器」导入或自己编写。")
        intro.setWordWrap(True)
        intro.setObjectName("muted")
        box.addWidget(intro)
        self.kind = QComboBox()
        self.kind.setAccessibleName("工人类型")
        self.choices = backend_choices()
        for key,name,about,installed,note in self.choices:
            self.kind.addItem(f"{name}　·　{'已安装' if installed else '未安装'}" + ("" if note=="内置" else f"　·　{note.split('，')[0]}"),key)
        box.addWidget(self.kind)
        self.about = QLabel()
        self.about.setWordWrap(True)
        self.about.setObjectName("muted")
        box.addWidget(self.about)
        form = QFormLayout()
        form.setSpacing(10)
        self.name = QLineEdit()
        form.addRow("名称",self.name)
        caps = QHBoxLayout()
        self.caps = {}
        for key,label in CAPABILITIES:
            check = QCheckBox(f"{label}（{key}）")
            self.caps[key] = check
            caps.addWidget(check)
        caps.addStretch()
        form.addRow("能做什么",caps)
        self.role = QComboBox()
        for title,value in (("主力：优先接单","PRIMARY"),("备用：主力不可用时接单","BACKUP"),("停用：先不派单","DISABLED")):
            self.role.addItem(title,value)
        form.addRow("派单角色",self.role)
        self.capacity = QSpinBox()
        self.capacity.setRange(1,32)
        form.addRow("最大并发",self.capacity)
        self.account = QComboBox()
        self.account.activated.connect(self.account_chosen)
        form.addRow("账号（额度池）",self.account)
        exe_row = QHBoxLayout()
        self.exe = QLabel()
        self.exe.setWordWrap(True)
        self.pick_program = QPushButton("选择程序…")
        self.pick_program.clicked.connect(self.pick)
        self.auto_program = QPushButton("自动查找")
        self.auto_program.clicked.connect(lambda:(setattr(self,"override",""),self.refresh_exe()))
        exe_row.addWidget(self.exe,1)
        exe_row.addWidget(self.pick_program)
        exe_row.addWidget(self.auto_program)
        form.addRow("程序",exe_row)
        box.addLayout(form)
        self.error = QLabel()
        self.error.setObjectName("error")
        self.error.setWordWrap(True)
        self.error.hide()
        box.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("添加工人")
        buttons.button(QDialogButtonBox.StandardButton.Ok).setObjectName("primary")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)
        self.kind.currentIndexChanged.connect(lambda *_:self.switch())
        index = self.kind.findData(backend or "codex")
        self.kind.setCurrentIndex(max(0,index))
        self.switch()

    def backend(self):
        return self.kind.currentData()

    def choose(self, backend):
        self.kind.setCurrentIndex(self.kind.findData(backend))

    def switch(self):
        backend = self.backend()
        info = next(c for c in self.choices if c[0]==backend)
        self.about.setText(info[2]+("" if info[4]=="内置" else f"\n适配器：{info[4]}"))
        self.name.setText(unique_name(self.db,backend))
        for key,check in self.caps.items():
            check.setChecked(key in default_tags(backend))
        self.override = ""
        self.fill_accounts()
        self.refresh_exe()

    def fill_accounts(self, select=None):
        from . import accounts
        backend = self.backend()
        self.account.clear()
        if backend=="script":
            self.account.addItem("不需要账号",None)
            self.account.setEnabled(False)
            return
        self.account.setEnabled(True)
        info = accounts.support(backend)
        self.account.addItem("未绑定账号" if info.get("required") else "本机默认登录（与在终端直接运行相同）",None)
        for r in accounts.listing(self.db,backend):
            self.account.addItem(f"{r['label']} · {accounts.KIND_NAMES[r['kind']]}",r["id"])
        if info.get("kinds"):
            self.account.addItem("新增账号…","new")
        if select is not None:
            self.account.setCurrentIndex(max(0,self.account.findData(select)))

    def account_chosen(self, *_):
        if self.account.currentData()!="new":
            return
        from . import accounts
        from .account_ui import NewAccountDialog
        dialog = NewAccountDialog(self,self.backend())
        while dialog.exec()==QDialog.DialogCode.Accepted:
            try:
                aid = accounts.create(self.db,self.w.home,self.backend(),executable_path=self.override,**dialog.values())
            except (ValueError,OSError) as exc:
                dialog.error.setText(str(exc))
                dialog.error.show()
                continue
            self.fill_accounts(aid)
            return
        self.account.setCurrentIndex(0)

    def found(self):
        from .runner import executable
        return executable(self.backend(),self.override)

    def refresh_exe(self):
        from .adapters import get
        adapter = get(self.backend())
        bundled = bool(self.backend()!=CHATGPT_API and adapter and adapter["detect"]["bundled_script"])
        self.pick_program.setVisible(not bundled)
        self.auto_program.setVisible(not bundled)
        path = self.found()
        if path:
            from .widgets import breakable
            self.exe.setText("随工作台提供" if bundled else ("已指定：" if self.override else "已找到：")+breakable(path))
            if self.role.currentData()=="DISABLED":
                self.role.setCurrentIndex(0)
        else:
            self.exe.setText("✗ 没有找到这个程序。先安装对应命令行工具，或点「选择程序…」指定它的 .exe；也可以先添加为停用，装好后再启用。")
            self.role.setCurrentIndex(self.role.findData("DISABLED"))

    def pick(self):
        from PySide6.QtWidgets import QFileDialog
        path,_ = QFileDialog.getOpenFileName(self,"选择程序","","程序 (*.exe)")
        if path:
            self.override = path
            self.refresh_exe()

    def values(self):
        return dict(name=self.name.text().strip(),backend=self.backend(),role=self.role.currentData(),
                    capacity=self.capacity.value(),tags=[k for k,c in self.caps.items() if c.isChecked()],
                    account=self.account.currentData() if self.account.currentData()!="new" else None,
                    executable=self.override)

    def save(self):
        from .accounts import needs_account
        v = self.values()
        problem = ""
        if not v["name"]:
            problem = "请填写工人名称"
        elif self.db.execute("SELECT 1 FROM workers WHERE name=?",(v["name"],)).fetchone():
            problem = f"已有名为「{v['name']}」的工人，请换一个名称"
        elif not v["tags"] and v["role"]!="DISABLED":
            problem = "至少勾选一项能力：没有能力标签的工人接不到任何阶段"
        elif v["role"]!="DISABLED" and needs_account(v):
            problem = "请选择账号，或先把这名工人添加为停用"
        if problem:
            self.error.setText(problem)
            self.error.show()
            return
        self.created = add_worker(self.db,**v)
        self.accept()


def add_worker(db, *, name, backend, role="PRIMARY", capacity=1, tags=(), account=None, executable="",
               priority=100, quota_group="", daily_cap=0):
    """Create a worker and point it at its account. Returns the new id."""
    with transaction(db):
        wid = db.execute("""INSERT INTO workers(name,backend,role,priority,capacity,tags,locks,quota_group,cooldown_scope,
                            daily_cap,executable) VALUES(?,?,?,?,?,?,'[]',?,'WORKER',?,?)""",
                         (name,backend,role,priority,capacity,encode(list(tags)),quota_group,daily_cap,executable)).lastrowid
        event(db,"WORKER","已新增工人 "+name)
        if account is not None:
            from .accounts import assign
            assign(db,wid,account)
        else:
            from .accounts import sync_blocks
            sync_blocks(db,db.execute("SELECT * FROM workers WHERE id=?",(wid,)).fetchone())
    return wid


def new_worker(window, backend=None):
    """Open the guided dialog; offer a connection test for model workers. Returns a status message or None."""
    from PySide6.QtWidgets import QMessageBox
    dialog = NewWorkerDialog(window,backend)
    if dialog.exec()!=QDialog.DialogCode.Accepted or dialog.created is None:
        return None
    row = window.db.execute("SELECT * FROM workers WHERE id=?",(dialog.created,)).fetchone()
    if row["backend"]!="script" and QMessageBox.question(window,"新增工人",
            f"已添加「{row['name']}」。要现在打开「账号与连接」登录并测试连接吗？")==QMessageBox.StandardButton.Yes:
        from .account_ui import AccountDialog
        AccountDialog(window,dialog.created).exec()
    return f"已新增工人「{row['name']}」" + ("（停用，装好程序后在工人页启用）" if row["role"]=="DISABLED" else "")

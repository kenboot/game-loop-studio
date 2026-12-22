from pathlib import Path
from collections import Counter
from datetime import datetime
from urllib.parse import unquote

from PySide6.QtCore import Qt,QUrl
from PySide6.QtGui import QColor,QDesktopServices,QFont,QIcon,QPainter,QPixmap

from .theme import T,dot,tone
from PySide6.QtWidgets import (QAbstractItemView,QComboBox,QDialog,QDialogButtonBox,QGraphicsScene,
    QGraphicsView,QHBoxLayout,QHeaderView,QLabel,QPushButton,QTableWidget,QTableWidgetItem,
    QTextBrowser,QVBoxLayout,QWidget)

STATUS = {"QUEUED":"排队中","WAITING_DEPS":"等待前置","RUNNING":"运行中","NEED_HUMAN":"需决定",
          "BLOCKED":"已阻塞","DONE":"已完成","FROZEN":"已冻结","FAILED":"执行失败",
          "PASS":"通过","REWORK":"返修","PRIMARY":"主力","BACKUP":"备用","DISABLED":"停用",
          "RATE_LIMITED":"服务商限流","LAUNCH_ERROR":"启动失败","TOOL_DENIED":"工具权限受限","AUTH_ERROR":"需要登录","TIMEOUT":"等待超时","COMPLETED":"已回件","CANCELLED":"已中断",
          "DRAFT":"草稿","PLANNING":"规划中","CONFIRMED":"已确认","DISCARDED":"已放弃"}


def button(label, slot, primary=False):
    b = QPushButton(label)
    if primary:
        b.setObjectName("primary")
    b.clicked.connect(lambda: slot())
    return b


def light_icon(color):
    colors = {"red":T["danger"],"amber":T["warn"],"green":T["ok"],"gray":T["gray"],"blue":T["info"]}
    pix = QPixmap(16,16)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(colors[color]))
    painter.drawEllipse(2,2,12,12)
    painter.end()
    return QIcon(pix)


def heading(text):
    label = QLabel(text)
    label.setObjectName("heading")
    return label


def bar(*widgets):
    layout = QHBoxLayout()
    for w in widgets:
        if w is None:
            layout.addStretch()
        else:
            layout.addWidget(w)
    return layout


class Table(QTableWidget):
    """A table that explains itself when empty instead of showing a blank box."""

    def __init__(self, rows, columns, empty=""):
        super().__init__(rows,columns)
        self.empty = empty

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.rowCount() or not self.empty:
            return
        painter = QPainter(self.viewport())
        rect = self.viewport().rect().adjusted(20,20,-20,-20)
        title,_,hint = self.empty.partition("\n")
        font = QFont(self.font())
        font.setPointSizeF(11)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor(T["text2"]))
        top = rect.center().y()-30
        painter.drawText(rect.adjusted(0,top-rect.top(),0,0),Qt.AlignmentFlag.AlignHCenter|Qt.AlignmentFlag.AlignTop,title)
        if hint:
            font.setBold(False)
            font.setPointSizeF(9.5)
            painter.setFont(font)
            painter.setPen(QColor(T["muted"]))
            painter.drawText(rect.adjusted(0,top-rect.top()+30,0,0),
                             Qt.AlignmentFlag.AlignHCenter|Qt.AlignmentFlag.AlignTop|Qt.TextFlag.TextWordWrap,hint)
        painter.end()


def table(headers, empty=""):
    t = Table(0,len(headers),empty)
    t.setHorizontalHeaderLabels(headers)
    t.verticalHeader().hide()
    t.verticalHeader().setDefaultSectionSize(40)
    t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    t.horizontalHeader().setStretchLastSection(True)
    t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    t.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    t.setShowGrid(False)
    t.setAlternatingRowColors(False)
    t.setMouseTracking(True)
    t.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft|Qt.AlignmentFlag.AlignVCenter)
    t.horizontalHeader().setHighlightSections(False)
    return t


def tint(t, column):
    """Colour a status column by meaning: red needs fixing, amber needs you, blue is moving, green is done."""
    for n in range(t.rowCount()):
        cell = t.item(n,column)
        if cell is None:
            continue
        name = tone(cell.text())
        if name:
            cell.setForeground(QColor(T["muted"] if name=="gray" else T[name]))
            cell.setIcon(dot(T[name],8))


def selected(t):
    cell = t.item(t.currentRow(),0)
    return cell.data(Qt.ItemDataRole.UserRole) if cell else None


def fill(t, rows):
    before = selected(t)
    t.blockSignals(True)
    t.setRowCount(len(rows))
    select = 0
    for idx,(key,values) in enumerate(rows):
        if key == before:
            select = idx
        for col,value in enumerate(values):
            cell = QTableWidgetItem(str(value))
            cell.setToolTip(str(value))
            if col == 0:
                cell.setData(Qt.ItemDataRole.UserRole,key)
            t.setItem(idx,col,cell)
    if rows:
        t.selectRow(select)
    t.blockSignals(False)


class ImageView(QGraphicsView):
    def __init__(self,path):
        super().__init__()
        self.canvas = QGraphicsScene(self)
        self.setScene(self.canvas)
        pix = QPixmap(str(path))
        self.object = self.canvas.addPixmap(pix)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.initial = True

    def showEvent(self,event):
        super().showEvent(event)
        if self.initial:
            self.fitInView(self.object,Qt.AspectRatioMode.KeepAspectRatio)
            self.initial = False

    def wheelEvent(self,event):
        scale = 1.2 if event.angleDelta().y()>0 else 1/1.2
        self.scale(scale,scale)


class EvidencePane(QWidget):
    images={".png",".jpg",".jpeg",".webp",".bmp",".gif"}
    documents={".md",".txt",".log",".json",".jsonl",".yaml",".yml",".csv",".tsv",".toml"}
    assets={".wav",".wave",".mp3",".ogg",".opus",".flac",".m4a",".aac",".aiff",".mid",
            ".mp4",".mov",".avi",".webm",".mkv",".pdf",".docx",".xlsx",".pptx",
            ".svg",".tif",".tiff",".psd",".kra",".blend",".glb",".gltf",".fbx",".obj",".zip",".7z"}

    def __init__(self,values,origins,index,*,table_preview=None,snapshots=None):
        super().__init__()
        self.origins=origins
        self.table_preview=table_preview
        self.snapshots=snapshots or {}
        pane=QVBoxLayout(self)
        pane.setContentsMargins(0,0,0,0)
        self.choose=QComboBox()
        self.choose.setMinimumContentsLength(16)
        self.choose.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        repeated=Counter(p.name for p in values)
        for p in values:
            context=(origins.get(p) or [p.parent.name])[0]
            label=p.name if repeated[p.name]==1 else f"{p.name}　·　{context}"
            self.choose.addItem(label,str(p))
            self.choose.setItemData(self.choose.count()-1,str(p),Qt.ItemDataRole.ToolTipRole)
        labels=Counter(self.choose.itemText(i) for i in range(self.choose.count()))
        for i,p in enumerate(values):
            label=self.choose.itemText(i)
            if labels[label]>1:
                self.choose.setItemText(i,f"{label}　·　{p.parent}")
        self.choose.setCurrentIndex(index)
        pane.addWidget(self.choose)
        self.info=QLabel()
        self.info.setWordWrap(True)
        self.info.setTextFormat(Qt.TextFormat.PlainText)
        self.info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        pane.addWidget(self.info)
        self.open_file=button("打开文件",self.open_selected)
        self.open_folder=button("打开所在文件夹",lambda:self.open_selected(folder=True))
        pane.addLayout(bar(self.open_file,self.open_folder,None))
        self.preview=QVBoxLayout()
        pane.addLayout(self.preview,1)
        self.choose.currentIndexChanged.connect(self.display)
        self.display()

    def open_selected(self,folder=False):
        path=Path(self.choose.currentData())
        target=path.parent if folder and not path.is_dir() else path
        if not (target.is_dir() if folder else target.is_file()):
            self.display()
        elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))):
            self.display()
            self.info.setText(self.info.text()+"\n系统未能打开所选文件或文件夹。")

    def filter_by_name(self,text):
        text = text.strip().casefold()
        matching = []
        for index in range(self.choose.count()):
            match = text in self.choose.itemText(index).casefold()
            self.choose.view().setRowHidden(index,not match)
            if match:
                matching.append(index)
        self.choose.setEnabled(bool(matching))
        if matching and self.choose.currentIndex() not in matching:
            self.choose.setCurrentIndex(matching[0])
        return len(matching)

    def display(self,*_):
        while self.preview.count():
            previous = self.preview.takeAt(0).widget()
            previous.hide()
            previous.deleteLater()
        path=Path(self.choose.currentData())
        suffix=path.suffix.lower()
        info=[]
        if origins:=self.origins.get(path):
            info.append("来源　"+" / ".join(origins))
            if len(origins)>1:
                info.append("这些运行共用此路径，当前显示磁盘上的文件。")
        exists=path.is_file()
        snapshot=self.snapshots.get(path)
        self.open_file.setText("打开磁盘文件" if snapshot is not None else "打开文件")
        self.open_file.setEnabled(exists and suffix in (self.images | self.documents | self.assets))
        is_folder=path.is_dir()
        self.open_folder.setText("打开交付文件夹" if is_folder else "打开所在文件夹")
        self.open_folder.setEnabled(is_folder or path.parent.is_dir())
        browser=QTextBrowser()
        browser.setOpenLinks(False)
        if is_folder and snapshot is None:
            browser.setPlainText("点击「打开交付文件夹」查看其中的内容。")
            self.preview.addWidget(browser)
            self.info.setText("\n".join([*info,"交付文件夹",str(path)]))
            return
        try:
            if snapshot is not None:
                info.append("签收时保存的内容")
                if not exists:
                    info.append("磁盘上的文件当前不可用")
            elif not exists:
                raise FileNotFoundError()
            else:
                stat=path.stat()
                modified=datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                info.append(f"文件修改于 {modified}　·　{stat.st_size:,} 字节")
            table = self.table_preview(path) if self.table_preview else None
            if table is not None:
                browser.deleteLater()
                self.preview.addWidget(table)
            elif suffix in self.images:
                image=ImageView(path)
                if image.object.pixmap().isNull():
                    image.deleteLater()
                    raise ValueError("无法预览此图片，可打开文件查看。")
                browser.deleteLater()
                self.preview.addWidget(image)
            else:
                if suffix in self.documents:
                    content=snapshot
                    if content is None:
                        with path.open("rb") as stream:
                            content=stream.read(256000).decode("utf-8-sig","replace")
                    if suffix==".md":
                        browser.setMarkdown(content)
                        browser.anchorClicked.connect(self.follow_link)
                    else:
                        browser.setPlainText(content)
                elif self.open_file.isEnabled():
                    browser.setPlainText("点击「打开文件」使用系统默认应用查看或播放。")
                else:
                    browser.setPlainText("点击「打开所在文件夹」查看此文件。")
                self.preview.addWidget(browser)
        except (OSError,ValueError) as exc:
            if isinstance(exc,FileNotFoundError):
                self.open_file.setEnabled(False)
                info.append("文件缺失")
                browser.setPlainText("原交付位置没有此文件，文件可能已移动或删除。")
            else:
                browser.setPlainText(str(exc))
            self.preview.addWidget(browser)
        self.info.setText("\n".join([*info,str(path)]))

    def follow_link(self,url):
        if url.scheme() not in ("","file"):
            return
        base=Path(self.choose.currentData()).parent
        target=Path(url.toLocalFile()) if url.isLocalFile() else base/unquote(url.path())
        index=self.choose.findData(str(target.resolve()))
        if index>=0:
            self.choose.setCurrentIndex(index)


def evidence_dialog(parent, paths, origins=None):
    dlg = QDialog(parent)
    dlg.setWindowTitle("交付文件与运行日志")
    dlg.resize(920,620)
    layout = QVBoxLayout(dlg)
    panes = QHBoxLayout()
    layout.addLayout(panes)
    values=list(dict.fromkeys(Path(p).resolve() for p in paths))
    origins={Path(p).resolve():[origin] if isinstance(origin,str) else list(origin)
             for p,origin in (origins or {}).items()}
    for index in range(min(2,len(values))):
        panes.addWidget(EvidencePane(values,origins,index),1)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
    buttons.rejected.connect(dlg.reject)
    layout.addWidget(buttons)
    dlg.exec()


# ---------- layout helpers ----------

from PySide6.QtCore import QPoint,QRect,QSize
from PySide6.QtWidgets import QLayout,QStyle,QStyleOptionComboBox,QStylePainter


class FlowLayout(QLayout):
    """Places items left to right and wraps to the next row when the width runs out (cards, chips)."""

    def __init__(self, parent=None, spacing=14):
        super().__init__(parent)
        self.items = []
        self.gap = spacing
        self.setContentsMargins(0,0,0,0)

    def addItem(self, item):
        self.items.append(item)

    def count(self):
        return len(self.items)

    def itemAt(self, index):
        return self.items[index] if 0<=index<len(self.items) else None

    def takeAt(self, index):
        return self.items.pop(index) if 0<=index<len(self.items) else None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self.arrange(QRect(0,0,width,0),True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self.arrange(rect,False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for item in self.items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        return size+QSize(margins.left()+margins.right(),margins.top()+margins.bottom())

    def arrange(self, rect, measure):
        x,y,row = rect.x(),rect.y(),0
        for item in self.items:
            hint = item.sizeHint()
            if x+hint.width()>rect.right()+1 and x>rect.x():
                x,y,row = rect.x(),y+row+self.gap,0
            if not measure:
                item.setGeometry(QRect(QPoint(x,y),hint))
            x += hint.width()+self.gap
            row = max(row,hint.height())
        return y+row-rect.y()


class ElidedComboBox(QComboBox):
    """A combo box that shortens long entries with … instead of cutting them off, and shows the full text on hover."""

    def __init__(self, *args, minimum=12):
        super().__init__(*args)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(minimum)
        self.currentTextChanged.connect(lambda text:self.setToolTip(text if self.fontMetrics().horizontalAdvance(text)>self.width()-40 else self.toolTip()))

    def paintEvent(self, _):
        painter = QStylePainter(self)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox,option)
        field = self.style().subControlRect(QStyle.ComplexControl.CC_ComboBox,option,QStyle.SubControl.SC_ComboBoxEditField,self)
        option.currentText = self.fontMetrics().elidedText(option.currentText,Qt.TextElideMode.ElideRight,max(10,field.width()-4))
        painter.drawControl(QStyle.ControlElement.CE_ComboBoxLabel,option)


def breakable(path):
    """A file path that may wrap at its separators inside a word-wrapping label."""
    return str(path).replace("\\","\​").replace("/","/​")


def note_dialog(parent, title, label, context="", required=False, placeholder="", options=()):
    """Ask for a written note under a long piece of context (a worker's question, a decision).
    The context wraps and scrolls inside the dialog, so the window never grows wider than the screen.
    Returns (text, ok) like QInputDialog.getMultiLineText; with `options` [(label, checked), …] also the tick states."""
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QPlainTextEdit
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    layout = QVBoxLayout(dlg)
    layout.setSpacing(10)
    if context:
        about = QTextBrowser()
        about.setPlainText(context)
        about.setOpenExternalLinks(False)
        about.setLineWrapMode(QTextBrowser.LineWrapMode.WidgetWidth)
        about.setMinimumHeight(120)
        layout.addWidget(about,3)
    prompt = QLabel(label)
    prompt.setWordWrap(True)
    prompt.setObjectName("section")
    layout.addWidget(prompt)
    edit = QPlainTextEdit()
    edit.setPlaceholderText(placeholder)
    edit.setMinimumHeight(110)
    layout.addWidget(edit,2)
    from PySide6.QtWidgets import QCheckBox
    ticks = []
    for text,checked in options:
        tick = QCheckBox(text)
        tick.setChecked(checked)
        layout.addWidget(tick)
        ticks.append(tick)
    error = QLabel("请先填写内容")
    error.setObjectName("error")
    error.hide()
    layout.addWidget(error)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
    buttons.button(QDialogButtonBox.StandardButton.Ok).setText("确定")
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
    def accept():
        if required and not edit.toPlainText().strip():
            error.show()
            edit.setFocus()
            return
        dlg.accept()
    buttons.accepted.connect(accept)
    buttons.rejected.connect(dlg.reject)
    layout.addWidget(buttons)
    screen = (parent.screen() if parent is not None else None) or QGuiApplication.primaryScreen()
    room = screen.availableGeometry() if screen else None
    width,height = (760,600) if context else (620,360)
    if room is not None:
        width,height = min(width,room.width()-80),min(height,room.height()-80)
    dlg.resize(width,height)
    edit.setFocus()
    ok = bool(dlg.exec())
    if options:
        return edit.toPlainText().strip(),ok,[t.isChecked() for t in ticks]
    return edit.toPlainText().strip(),ok

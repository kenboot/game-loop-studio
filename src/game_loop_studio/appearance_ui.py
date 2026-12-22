"""设置 → 应用 → 外观：主题皮肤（带预览，点一下立即生效）与窗口标题栏样式。"""
from PySide6.QtCore import QRectF,QSize,Qt
from PySide6.QtGui import QColor,QFont,QPainter,QPainterPath,QPen
from PySide6.QtWidgets import QAbstractButton,QButtonGroup,QLabel,QWidget

from . import theme
from .store import set_setting as put
from .widgets import bar


class ThemeCard(QAbstractButton):
    """A miniature of the workbench painted in one skin's colours."""

    def __init__(self, key):
        super().__init__()
        self.key = key
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(QSize(236,192))
        if key==theme.AUTO:
            label,about = "跟随系统","Windows 浅色时用「陶土」，深色时用「夜航」"
        else:
            label,about = theme.THEMES[key]["label"],theme.THEMES[key]["about"]
        self.label,self.about = label,about
        self.setToolTip(f"{label}：{about}")
        self.setAccessibleName(f"主题 {label}")

    def palettes(self):
        if self.key==theme.AUTO:
            return [theme.THEMES["clay"],theme.THEMES["night"]]
        return [theme.THEMES[self.key]]

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        frame = QRectF(self.rect()).adjusted(2,2,-2,-2)
        current = theme.T
        p.setPen(QPen(QColor(current["accent"] if self.isChecked() else current["border"]),2.4 if self.isChecked() else 1))
        p.setBrush(QColor(current["surface"]))
        p.drawRoundedRect(frame,12,12)
        preview = QRectF(frame.x()+10,frame.y()+10,frame.width()-20,104)
        skins = self.palettes()
        p.save()
        rounded = QPainterPath()
        rounded.addRoundedRect(preview,8,8)
        p.setClipPath(rounded)
        for index,s in enumerate(skins):
            part = QRectF(preview.x()+index*preview.width()/len(skins),preview.y(),preview.width()/len(skins),preview.height())
            if len(skins)==1:
                part = preview
            p.save()
            p.setClipRect(part,Qt.ClipOperation.IntersectClip)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(s["bg"]))
            p.drawRect(preview)
            p.setBrush(QColor(s["nav"]))
            p.drawRect(QRectF(preview.x(),preview.y(),48,preview.height()))
            p.setBrush(QColor(s["nav_sel"]))
            p.drawRoundedRect(QRectF(preview.x()+6,preview.y()+24,36,9),3,3)
            p.setBrush(QColor(s["nav_text"]))
            for n in range(3):
                p.drawRoundedRect(QRectF(preview.x()+9,preview.y()+40+n*12,26,4),2,2)
            p.setBrush(QColor(s["logo1"]))
            p.drawRoundedRect(QRectF(preview.x()+8,preview.y()+8,10,10),3,3)
            card = QRectF(preview.x()+58,preview.y()+12,preview.width()-68,40)
            p.setBrush(QColor(s["surface"]))
            p.setPen(QPen(QColor(s["border"]),1))
            p.drawRoundedRect(card,s["r_md"],s["r_md"])
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(s["text"]))
            p.drawRoundedRect(QRectF(card.x()+10,card.y()+10,70,6),3,3)
            p.setBrush(QColor(s["muted"]))
            p.drawRoundedRect(QRectF(card.x()+10,card.y()+23,110,4),2,2)
            p.setBrush(QColor(s["accent"]))
            p.drawRoundedRect(QRectF(preview.x()+58,preview.y()+64,58,20),s["r_md"],s["r_md"])
            for n,key in enumerate(("ok","warn","info")):
                p.setBrush(QColor(s[key]))
                p.drawEllipse(QRectF(preview.x()+128+n*16,preview.y()+70,8,8))
            p.restore()
        p.restore()
        p.setPen(QPen(QColor(current["border"]),1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(preview,8,8)
        font = QFont(self.font())
        font.setPointSizeF(10.5)
        font.setBold(True)
        p.setFont(font)
        p.setPen(QColor(current["text"]))
        p.drawText(QRectF(frame.x()+12,preview.bottom()+8,frame.width()-24,20),Qt.AlignmentFlag.AlignLeft,
                   self.label+("（当前）" if self.isChecked() else ""))
        font.setBold(False)
        font.setPointSizeF(8.5)
        p.setFont(font)
        p.setPen(QColor(current["muted"]))
        p.drawText(QRectF(frame.x()+12,preview.bottom()+28,frame.width()-24,30),
                   Qt.AlignmentFlag.AlignLeft|Qt.TextFlag.TextWordWrap,self.about)


def build(panel, window):
    """Fill the 外观 page of the settings panel."""
    page = panel.page("应用","外观","主题与窗口")
    intro = QLabel("选一套主题，点一下立即生效，所有页面、对话框和标题栏一起换色。")
    intro.setObjectName("muted")
    intro.setWordWrap(True)
    page.addWidget(intro)
    grid_host = QWidget()
    from .widgets import FlowLayout
    grid = FlowLayout(grid_host)
    group = QButtonGroup(grid_host)
    group.setExclusive(True)
    cards = {}
    for index,key in enumerate([*theme.names(),theme.AUTO]):
        card = ThemeCard(key)
        group.addButton(card)
        cards[key] = card
        grid.addWidget(card)
        card.clicked.connect(lambda _=False,k=key:choose(k))
    page.addWidget(grid_host)

    def mark():
        if theme.chosen in cards:
            cards[theme.chosen].setChecked(True)
        for card in cards.values():
            card.update()

    def choose(key):
        put(window.db,"ui_theme",key)
        label = window.retheme(key)
        mark()
        window.notice(f"已切换到「{'跟随系统 · ' if key==theme.AUTO else ''}{label}」主题")

    mark()
    window.theme_cards = cards
    chrome_label = QLabel("窗口标题栏")
    chrome_label.setObjectName("section")
    page.addWidget(chrome_label)
    from .widgets import ElidedComboBox
    mode = ElidedComboBox(minimum=16)
    mode.addItem("自定义标题栏（推荐）：顶栏即标题栏，按钮随主题配色","custom")
    mode.addItem("系统标题栏：使用 Windows 原生标题栏，并按主题着色","system")
    mode.setCurrentIndex(max(0,mode.findData(getattr(window,"chrome_mode","custom"))))
    window.chrome_choice = mode
    note = QLabel("两种方式都支持拖到屏幕边缘分屏、Win+方向键和边缘缩放。切换后下次启动生效。")
    note.setObjectName("muted")
    note.setWordWrap(True)
    def save_chrome():
        put(window.db,"window_chrome",mode.currentData())
        changed = mode.currentData()!=window.chrome_mode
        return ("已保存标题栏样式，重新打开工作台后生效" if changed else "已恢复为当前使用的标题栏样式")
    mode.currentIndexChanged.connect(lambda *_:window.notice(save_chrome(),5000))
    page.addLayout(bar(mode,None))
    page.addWidget(note)
    page.addStretch()
    return cards

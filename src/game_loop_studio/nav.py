"""左侧导航：分组的页面入口、待办角标、滑动的选中指示，可折叠为图标栏。
页面本身仍放在 QTabWidget 里（标签栏隐藏），因此 tabs 的索引与文字仍是各处使用的唯一入口。"""
from PySide6.QtCore import QEasingCurve,QRectF,QSize,Qt
from PySide6.QtGui import QColor,QFont,QPainter
from PySide6.QtWidgets import QAbstractButton,QButtonGroup,QFrame,QHBoxLayout,QLabel,QToolButton,QVBoxLayout,QWidget

from . import motion
from .theme import T,pixmap

GROUPS = (("交付",(("输入需求","request"),("结果与意见","results"),("交付报告","results"))),
          ("工作",(("任务板","board"),("需你决定","decision"),("流程编排","flow"))),
          ("资源",(("工人与额度","workers"),("环境检测","health"))),
          ("复盘",(("工作汇报","report"),("复盘与绩效","insights"))),
          ("系统",(("设置","settings"),("使用指南","guide"))))
WIDE,NARROW = 224,64
# Pages for whoever configures the workbench; a studio that only hands in work and takes results does without them.
EXPERT = ("需你决定","流程编排","工人与额度","环境检测","复盘与绩效")


def expert_mode(db):
    """Whether the expert pages are shown (setting expert_mode; on unless switched off)."""
    row = db.execute("SELECT value FROM settings WHERE key='expert_mode'").fetchone()
    return not row or row[0]!="0"


class NavButton(QAbstractButton):
    def __init__(self, text, icon, index):
        super().__init__()
        self.label,self.icon_name,self.index = text,icon,index
        self.badge = 0
        self.hover = 0.0
        self.pop = 1.0
        self.compact = False
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(40)
        self.setAccessibleName(text)
        self.setToolTip(text)

    def sizeHint(self):
        return QSize(WIDE-20,40)

    def set_badge(self, count):
        if count==self.badge:
            return
        grew = count>self.badge
        self.badge = count
        self.setAccessibleName(self.label+(f"，{count} 项" if count else ""))
        if grew:
            anim = motion.slide_value(self,1.6,1.0,lambda v:self._set("pop",v),420,"_popanim")
            if anim:
                anim.setEasingCurve(QEasingCurve.Type.OutBack)
        self.update()

    def _set(self, key, value):
        try:
            setattr(self,key,value)
            self.update()
        except RuntimeError:
            pass

    def enterEvent(self, event):
        motion.slide_value(self,self.hover,1.0,lambda v:self._set("hover",v),160,"_hoveranim")
        super().enterEvent(event)

    def leaveEvent(self, event):
        motion.slide_value(self,self.hover,0.0,lambda v:self._set("hover",v),220,"_hoveranim")
        super().leaveEvent(event)

    def paintEvent(self, _):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(2,2,-2,-2)
        if self.hover>0.01 and not self.isChecked():
            painter.setPen(Qt.PenStyle.NoPen)
            hover = QColor(T["nav_hover"])
            hover.setAlphaF(min(1.0,self.hover))
            painter.setBrush(hover)
            painter.drawRoundedRect(rect,9,9)
        color = T["nav_active"] if self.isChecked() else T["nav_text"]
        icon_x = (self.width()-20)/2 if self.compact else 16
        painter.drawPixmap(int(icon_x),int((self.height()-20)/2),pixmap(self.icon_name,color,20,1.8))
        if not self.compact:
            font = QFont(self.font())
            font.setPointSizeF(10)
            font.setWeight(QFont.Weight.DemiBold if self.isChecked() else QFont.Weight.Normal)
            painter.setFont(font)
            painter.setPen(QColor(color))
            painter.drawText(QRectF(46,0,self.width()-90,self.height()),
                             Qt.AlignmentFlag.AlignVCenter|Qt.AlignmentFlag.AlignLeft,self.label)
        if self.badge:
            text = str(self.badge) if self.badge<100 else "99+"
            font = QFont(self.font())
            font.setPointSizeF(8)
            font.setBold(True)
            painter.setFont(font)
            width = max(18,painter.fontMetrics().horizontalAdvance(text)+10)*self.pop
            height = 18*self.pop
            if self.compact:
                center_x,center_y = self.width()/2+11,self.height()/2-9
            else:
                center_x,center_y = self.width()-12-width/2,self.height()/2
            pill = QRectF(center_x-width/2,center_y-height/2,width,height)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(T["badge"]))
            painter.drawRoundedRect(pill,height/2,height/2)
            painter.setPen(QColor(T["badge_text"]))
            painter.drawText(pill,Qt.AlignmentFlag.AlignCenter,text)


class NavBar(QFrame):
    def __init__(self, tabs, logo):
        super().__init__()
        self.setObjectName("sidebar")
        self.tabs = tabs
        self.compact = False
        self.manual = None  # None: follow the window width; True/False: the operator's choice
        self.sel_from = None
        self.sel_t = 1.0
        self.setFixedWidth(WIDE)
        box = QVBoxLayout(self)
        box.setContentsMargins(10,10,10,12)
        box.setSpacing(2)
        # The logo row doubles as part of the window's title bar (drag to move, double-click to maximise).
        self.head = QWidget()
        self.head.setObjectName("navHead")
        self.head.setMinimumHeight(44)
        head = QHBoxLayout(self.head)
        head.setContentsMargins(8,4,0,8)
        head.setSpacing(10)
        self.logo = QLabel()
        self.logo.setPixmap(logo)
        self.logo.setFixedSize(30,30)
        self.logo.setScaledContents(True)
        self.brand = QLabel("Game Loop Studio")
        self.brand.setObjectName("brand")
        head.addWidget(self.logo)
        head.addWidget(self.brand,1)
        box.addWidget(self.head)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.buttons = {}
        self.titles = []
        self.sections = []
        names = {tabs.tabText(i).split(" · ")[0]:i for i in range(tabs.count())}
        for title,entries in GROUPS:
            label = QLabel(title)
            label.setObjectName("navGroup")
            label.setAccessibleName(title)
            self.titles.append(label)
            box.addWidget(label)
            members = []
            self.sections.append((label,members))
            for text,icon_name in entries:
                if text not in names:
                    continue
                b = NavButton(text,icon_name,names[text])
                self.group.addButton(b)
                b.clicked.connect(lambda _=False,i=names[text]:self.tabs.setCurrentIndex(i))
                self.buttons[names[text]] = b
                members.append(b)
                box.addWidget(b)
        box.addStretch()
        self.toggle = QToolButton()
        self.toggle.setObjectName("navToggle")
        self.toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle.clicked.connect(lambda:self.set_compact(not self.compact,manual=True))
        box.addWidget(self.toggle,0,Qt.AlignmentFlag.AlignLeft)
        self.update_toggle()
        tabs.currentChanged.connect(self.select)
        self.select(tabs.currentIndex(),animate=False)

    def show_expert(self, on):
        """Show or hide the expert pages; a section whose pages are all hidden loses its title too."""
        for b in self.buttons.values():
            b.setVisible(on or b.label not in EXPERT)
        for label,members in self.sections:
            label.setVisible(any(not b.isHidden() for b in members))
        current = self.buttons.get(self.tabs.currentIndex())
        if current is not None and current.isHidden() or not on:
            # Without the expert pages the workbench opens where a customer starts: handing in a requirement.
            start = next((i for i,b in self.buttons.items() if b.label=="输入需求" and not b.isHidden()),0)
            self.tabs.setCurrentIndex(start)

    def set_badge(self, index, count):
        if index in self.buttons:
            self.buttons[index].set_badge(count)

    def current_rect(self):
        b = self.buttons.get(self.tabs.currentIndex())
        return QRectF(b.geometry()) if b else None

    def select(self, index, animate=True):
        b = self.buttons.get(index)
        if not b:
            return
        self.sel_from = self.current_paint_rect()
        b.setChecked(True)
        if animate and self.sel_from is not None:
            motion.slide_value(self,0.0,1.0,self._move,300,"_selanim")
        else:
            self._move(1.0)

    def _move(self, t):
        try:
            self.sel_t = t
            self.update()
        except RuntimeError:
            pass

    def current_paint_rect(self):
        target = self.current_rect()
        if target is None:
            return None
        if self.sel_from is None or self.sel_t>=1.0:
            return target
        a,t = self.sel_from,self.sel_t
        return QRectF(a.x()+(target.x()-a.x())*t,a.y()+(target.y()-a.y())*t,
                      a.width()+(target.width()-a.width())*t,a.height()+(target.height()-a.height())*t)

    def paintEvent(self, event):
        super().paintEvent(event)
        rect = self.current_paint_rect()
        if rect is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(T["nav_sel"]))
        painter.drawRoundedRect(rect.adjusted(2,2,-2,-2),9,9)
        painter.setBrush(QColor(T["nav_accent"]))
        painter.drawRoundedRect(QRectF(rect.x()-8,rect.y()+11,4,rect.height()-22),2,2)

    def update_toggle(self):
        self.toggle.setIcon(self.toggle_icon())
        self.toggle.setIconSize(QSize(18,18))
        self.toggle.setToolTip("展开导航" if self.compact else "收起导航")
        self.toggle.setAccessibleName(self.toggle.toolTip())

    def toggle_icon(self):
        from PySide6.QtGui import QIcon
        return QIcon(pixmap("expand" if self.compact else "collapse",T["nav_text"],18,2.0))

    def set_compact(self, compact, manual=False):
        if manual:
            self.manual = compact
        if compact==self.compact:
            return
        self.compact = compact
        self.brand.setVisible(not compact)
        for label in self.titles:
            label.setText("" if compact else label.accessibleName())
        for b in self.buttons.values():
            b.compact = compact
            b.update()
        self.update_toggle()
        start,end = (WIDE,NARROW) if compact else (NARROW,WIDE)
        def step(value):
            try:
                self.setFixedWidth(int(value))
            except RuntimeError:
                pass
        motion.slide_value(self,float(start),float(end),step,240,"_widthanim")

    def fit(self, window_width):
        """Collapse automatically on narrow windows unless the operator chose a state."""
        want = window_width<1080 if self.manual is None else self.manual
        self.set_compact(want)

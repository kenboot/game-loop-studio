"""界面动效：页面淡入、数字滚动、状态呼吸灯、行变化闪烁、提示气泡与展开。
动效只改变呈现，不改变数据：控件的文字、可见性和选中状态都立即生效，动画只负责过渡。
可在 设置 → 应用 → 运行行为 → 界面动效 关闭。"""
from PySide6.QtCore import QEasingCurve,QRectF,QTimer,QVariantAnimation,Qt
from PySide6.QtGui import QBrush,QColor,QPainter
from PySide6.QtWidgets import QFrame,QGraphicsOpacityEffect,QHBoxLayout,QLabel,QPushButton,QWidget

from .theme import T,pixmap

_enabled = True
QWIDGETSIZE_MAX = 16777215


def enabled():
    return _enabled


def set_enabled(on):
    global _enabled
    _enabled = bool(on)


def animate(owner, start, end, ms, step, done=None, curve=QEasingCurve.Type.OutCubic, name="_anim"):
    """A value animation owned by `owner` (so it dies with it); replaces the owner's previous one of the same name."""
    previous = getattr(owner,name,None)
    if previous is not None:
        try:
            previous.stop()
        except RuntimeError:
            pass
    anim = QVariantAnimation(owner)
    anim.setStartValue(start)
    anim.setEndValue(end)
    anim.setDuration(ms)
    anim.setEasingCurve(curve)
    anim.valueChanged.connect(step)
    if done:
        anim.finished.connect(done)
    setattr(owner,name,anim)
    anim.start(QVariantAnimation.DeletionPolicy.DeleteWhenStopped)
    return anim


def fade_in(widget, ms=220):
    """Fade a page in after a switch. The effect is removed afterwards so nothing keeps rendering offscreen."""
    if not _enabled or widget is None or not widget.isVisible():
        return
    effect = QGraphicsOpacityEffect(widget)
    effect.setOpacity(0.0)
    widget.setGraphicsEffect(effect)
    def step(value):
        try:
            effect.setOpacity(value)
        except RuntimeError:
            pass
    def done():
        try:
            if widget.graphicsEffect() is effect:
                widget.setGraphicsEffect(None)
        except RuntimeError:
            pass
    animate(widget,0.0,1.0,ms,step,done,name="_fade")


def expand(widget, ms=260):
    """Show a widget by growing its height from zero; it is visible (isHidden() False) immediately."""
    if widget.isVisible() or not _enabled:
        widget.setVisible(True)
        return
    widget.setMaximumHeight(0)
    widget.setVisible(True)
    target = max(widget.sizeHint().height(),widget.minimumSizeHint().height())
    def step(value):
        try:
            widget.setMaximumHeight(int(value))
        except RuntimeError:
            pass
    def done():
        try:
            widget.setMaximumHeight(QWIDGETSIZE_MAX)
        except RuntimeError:
            pass
    animate(widget,0,target,ms,step,done,name="_expand")


def repolish(widget, **properties):
    """Set dynamic properties used by the stylesheet (e.g. alert="true") and refresh the look."""
    changed = False
    for key,value in properties.items():
        value = "true" if value is True else "false" if value is False else value
        if widget.property(key)!=value:
            widget.setProperty(key,value)
            changed = True
    if changed:
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()


class CountLabel(QLabel):
    """A number that rolls to its new value. text() always returns the target, so code reading it sees real data."""

    def __init__(self, text="0"):
        super().__init__(text)
        self._target = text

    def text(self):
        return self._target

    def setText(self, text):
        text = str(text)
        old = self._target
        self._target = text
        if not (_enabled and old.isdigit() and text.isdigit() and old!=text and self.isVisible()):
            super().setText(text)
            return
        start,end = int(old),int(text)
        def step(value):
            try:
                QLabel.setText(self,str(round(value)))
            except RuntimeError:
                pass
        def done():
            try:
                QLabel.setText(self,self._target)
            except RuntimeError:
                pass
        animate(self,float(start),float(end),min(700,260+abs(end-start)*40),step,done,name="_roll")


class StatusDot(QWidget):
    """A coloured dot; while `live`, a soft halo breathes around it."""

    def __init__(self, color=None, size=18):
        super().__init__()
        self.setFixedSize(size,size)
        self._color = QColor(color or T["gray"])
        self._phase = 0.0
        self._live = False
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setLoopCount(-1)
        self._anim.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._anim.valueChanged.connect(self._tick)

    def _tick(self, value):
        self._phase = value
        self.update()

    def set_state(self, color, live=False, period=1800):
        color = QColor(color)
        live = live and _enabled
        if color==self._color and live==self._live and self._anim.duration()==period:
            return
        self._color = color
        self._live = live
        self._anim.setDuration(period)
        if live and self._anim.state()!=QVariantAnimation.State.Running:
            self._anim.start()
        elif not live:
            self._anim.stop()
            self._phase = 0.0
        self.update()

    def paintEvent(self, _):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        center = QRectF(self.rect()).center()
        core = self.width()*0.22
        if self._live:
            halo = QColor(self._color)
            halo.setAlphaF(0.35*(1-self._phase))
            painter.setBrush(halo)
            radius = core+(self.width()/2-core)*self._phase
            painter.drawEllipse(center,radius,radius)
        painter.setBrush(self._color)
        painter.drawEllipse(center,core,core)


class Toast(QFrame):
    """A short message that drops in at the top right of the window and fades away."""
    MARKS = {"✓":("check","toast_ok"),"⚠":("alert","warn"),"🔔":("bell","warn"),"📋":("info","toast_ok")}

    def __init__(self, window):
        super().__init__(window)
        self.setObjectName("toast")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        line = QHBoxLayout(self)
        line.setContentsMargins(14,10,16,10)
        line.setSpacing(10)
        self.mark = QLabel()
        self.mark.setFixedSize(18,18)
        self.text = QLabel()
        self.text.setObjectName("toastText")
        self.text.setWordWrap(True)
        self.text.setTextFormat(Qt.TextFormat.PlainText)
        line.addWidget(self.mark,0,Qt.AlignmentFlag.AlignTop)
        line.addWidget(self.text,1)
        self.action = None
        self.action_button = QPushButton("去处理")
        self.action_button.clicked.connect(self.activate)
        self.action_button.hide()
        line.addWidget(self.action_button)
        self.effect = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self.effect)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.leave)
        self.hide()

    def place(self, lift=0.0):
        window = self.parentWidget()
        width = min(460,max(280,window.width()//3))
        self.setFixedWidth(width)
        self.adjustSize()
        # Top right, over the headline numbers: never on top of the action buttons at the bottom of a page.
        self.move(window.width()-width-22,int(62-lift))

    def activate(self):
        action,self.action = self.action,None
        self.timer.stop()
        self.hide()
        if action:
            action()

    def pop(self, message, ms=4500, mark="✓ ", action=None):
        name,key = self.MARKS.get(mark.strip(),("info","toast_ok"))
        color = T[key] if key!="warn" or not T["dark"] else T["warn_s"]
        self.mark.setPixmap(pixmap(name,color,18,2.2))
        self.text.setText(message)
        self.action = action
        self.action_button.setVisible(action is not None)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents,action is None)
        self.timer.start(max(2500,min(ms,7000)))
        self.raise_()
        self.show()
        if not _enabled:
            self.effect.setOpacity(1.0)
            self.place()
            return
        def step(value):
            try:
                self.effect.setOpacity(value)
                self.place(14*(1-value))
            except RuntimeError:
                pass
        animate(self,self.effect.opacity() if self.isVisible() else 0.0,1.0,260,step,name="_pop")

    def leave(self):
        if not _enabled:
            self.hide()
            return
        def step(value):
            try:
                self.effect.setOpacity(value)
            except RuntimeError:
                pass
        animate(self,self.effect.opacity(),0.0,380,step,self.hide,QEasingCurve.Type.InCubic,name="_pop")

    def follow(self):
        if self.isVisible():
            self.place()


def flash_rows(table, keys, color=None, ms=1400):
    """Briefly tint the rows whose first-column key is in `keys`, then fade back. Survives table refills."""
    if not _enabled or not keys:
        return
    base = QColor(color or T["accent"])
    keys = set(keys)
    def rows():
        for n in range(table.rowCount()):
            cell = table.item(n,0)
            if cell is not None and cell.data(Qt.ItemDataRole.UserRole) in keys:
                yield n
    def paint(alpha):
        try:
            tint = QColor(base)
            tint.setAlphaF(alpha)
            brush = QBrush(tint) if alpha>0.005 else QBrush()
            for n in rows():
                for col in range(table.columnCount()):
                    cell = table.item(n,col)
                    if cell is not None:
                        cell.setBackground(brush)
        except RuntimeError:
            pass
    animate(table,0.28,0.0,ms,paint,lambda:paint(0.0),QEasingCurve.Type.InQuad,name="_flash")


def slide_value(owner, start, end, step, ms=240, name="_slide"):
    if not _enabled:
        step(end)
        return None
    return animate(owner,start,end,ms,step,name=name)

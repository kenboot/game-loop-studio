"""窗口外观：自定义标题栏与系统标题栏配色。

自定义模式下去掉 Windows 默认标题栏，由工作台自己的顶栏和侧栏顶部充当拖动区域，右上角是主题配色的
最小化 / 最大化 / 关闭按钮。窗口仍保留系统边框样式，所以拖到屏幕边缘分屏、Win+方向键、边缘缩放、
窗口阴影、Windows 11 圆角和最大化按钮的「贴靠布局」都照常可用。

系统标题栏模式（或对话框）使用 Windows 原生标题栏，但在 Windows 11 上把标题栏、边框和文字染成当前主题色。"""
import ctypes
import sys
from ctypes import wintypes

from PySide6.QtCore import QEvent,QObject,QRectF,QSize,Qt
from PySide6.QtGui import QColor,QGuiApplication,QPainter
from PySide6.QtWidgets import (QAbstractButton,QAbstractScrollArea,QAbstractSpinBox,QApplication,QComboBox,
    QHBoxLayout,QLineEdit,QSlider,QTabBar,QWidget)

from .theme import T,pixmap

WM_NCCALCSIZE,WM_NCHITTEST = 0x0083,0x0084
WM_NCMOUSEMOVE,WM_NCLBUTTONDOWN,WM_NCLBUTTONUP,WM_NCMOUSELEAVE = 0x00A0,0x00A1,0x00A2,0x02A2
HTCLIENT,HTCAPTION,HTMAXBUTTON = 1,2,9
HTLEFT,HTRIGHT,HTTOP,HTTOPLEFT,HTTOPRIGHT,HTBOTTOM,HTBOTTOMLEFT,HTBOTTOMRIGHT = 10,11,12,13,14,15,16,17
BORDER = 6   # resize band in logical pixels


def native():
    """Custom chrome needs a real Windows desktop session (not tests, not remote previews)."""
    return sys.platform=="win32" and QGuiApplication.platformName()=="windows"


def edge_hit(x, y, width, height, border=BORDER):
    """Which resize edge a point is on, or None. Pure so it can be tested anywhere."""
    left,right,top,bottom = x<border,x>=width-border,y<border,y>=height-border
    if top and left:
        return HTTOPLEFT
    if top and right:
        return HTTOPRIGHT
    if bottom and left:
        return HTBOTTOMLEFT
    if bottom and right:
        return HTBOTTOMRIGHT
    if left:
        return HTLEFT
    if right:
        return HTRIGHT
    if top:
        return HTTOP
    if bottom:
        return HTBOTTOM
    return None


INTERACTIVE = (QAbstractButton,QComboBox,QLineEdit,QAbstractSpinBox,QAbstractScrollArea,QSlider,QTabBar)


def draggable(widget, surfaces):
    """True when a point on `widget` should move the window: it lies on a drag surface and not on a control."""
    while widget is not None:
        if isinstance(widget,INTERACTIVE):
            return False
        if widget in surfaces:
            return True
        widget = widget.parentWidget()
    return False


# ---------- window buttons ----------

class WindowButton(QAbstractButton):
    def __init__(self, kind, tip):
        super().__init__()
        self.kind = kind
        self.hover = False
        self.down = False
        self.setFixedSize(QSize(46,34))
        self.setToolTip(tip)
        self.setAccessibleName(tip)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def enterEvent(self, event):
        self.set_hover(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.set_hover(False)
        super().leaveEvent(event)

    def set_hover(self, on):
        if self.hover!=on:
            self.hover = on
            self.update()

    def paintEvent(self, _):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        active = self.hover or self.isDown() or self.down
        glyph = T["text2"]
        if active:
            if self.kind=="close":
                painter.fillRect(self.rect(),QColor(T["close_hover"]))
                glyph = "#ffffff"
            else:
                painter.fillRect(self.rect(),QColor(T["pressed"] if (self.isDown() or self.down) else T["sunken"]))
                glyph = T["text"]
        name = {"min":"win_min","max":"win_max","restore":"win_restore","close":"win_close"}[self.kind]
        size = 16
        painter.drawPixmap(int((self.width()-size)/2),int((self.height()-size)/2),pixmap(name,glyph,size,1.3))


class WindowControls(QWidget):
    """Minimise, maximise / restore and close, drawn in the current skin."""

    def __init__(self, window):
        super().__init__()
        self.window = window
        line = QHBoxLayout(self)
        line.setContentsMargins(0,0,0,0)
        line.setSpacing(0)
        self.minimize = WindowButton("min","最小化")
        self.maximize = WindowButton("max","最大化")
        self.close_button = WindowButton("close","关闭")
        self.minimize.clicked.connect(window.showMinimized)
        self.maximize.clicked.connect(self.toggle)
        self.close_button.clicked.connect(window.close)
        for b in (self.minimize,self.maximize,self.close_button):
            line.addWidget(b)
        self.sync()

    def toggle(self):
        if self.window.isMaximized():
            self.window.showNormal()
        else:
            self.window.showMaximized()

    def sync(self):
        maximized = self.window.isMaximized()
        self.maximize.kind = "restore" if maximized else "max"
        tip = "向下还原" if maximized else "最大化"
        self.maximize.setToolTip(tip)
        self.maximize.setAccessibleName(tip)
        self.maximize.update()


# ---------- Win32 plumbing ----------

if sys.platform=="win32":
    user32 = ctypes.windll.user32
    dwmapi = ctypes.windll.dwmapi

    class MARGINS(ctypes.Structure):
        _fields_ = [("left",ctypes.c_int),("right",ctypes.c_int),("top",ctypes.c_int),("bottom",ctypes.c_int)]

    class NCCALCSIZE_PARAMS(ctypes.Structure):
        _fields_ = [("rgrc",wintypes.RECT*3),("lppos",ctypes.c_void_p)]

    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.GetWindowLongPtrW.argtypes = [wintypes.HWND,ctypes.c_int]
    user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [wintypes.HWND,ctypes.c_int,ctypes.c_ssize_t]


def colorref(value):
    c = QColor(value)
    return c.red() | (c.green()<<8) | (c.blue()<<16)


def set_dwm(hwnd, attribute, value):
    if sys.platform!="win32":
        return False
    data = ctypes.c_int(value)
    try:
        return dwmapi.DwmSetWindowAttribute(wintypes.HWND(hwnd),attribute,ctypes.byref(data),ctypes.sizeof(data))==0
    except (OSError,AttributeError):
        return False


def paint_frame(widget, caption=None):
    """Colour a window's native title bar, border and caption text to match the skin (Windows 11; ignored elsewhere)."""
    if not native() or not widget.isWindow():
        return
    hwnd = int(widget.winId())
    set_dwm(hwnd,20,1 if T["dark"] else 0)                          # DWMWA_USE_IMMERSIVE_DARK_MODE
    set_dwm(hwnd,34,colorref(T["nav_border"] if caption=="nav" else T["border"]))  # DWMWA_BORDER_COLOR
    set_dwm(hwnd,35,colorref(T["bg"]))                              # DWMWA_CAPTION_COLOR
    set_dwm(hwnd,36,colorref(T["text"]))                            # DWMWA_TEXT_COLOR
    set_dwm(hwnd,33,2)                                              # DWMWA_WINDOW_CORNER_PREFERENCE: round


class FramePainter(QObject):
    """Colours every native window (dialogs, message boxes) as it appears."""

    def eventFilter(self, obj, event):
        if event.type()==QEvent.Type.Show and isinstance(obj,QWidget) and obj.isWindow() \
                and not getattr(obj,"custom_chrome",False):
            paint_frame(obj)
        return False


def repaint_all():
    for widget in QApplication.topLevelWidgets():
        if widget.isVisible() and widget.isWindow():
            if getattr(widget,"custom_chrome",False):
                paint_frame(widget,"nav")
            else:
                paint_frame(widget)


class Frameless:
    """Removes the system title bar of `window` but keeps native move, resize, snap, shadow and rounded corners."""

    def __init__(self, window, surfaces):
        self.window = window
        self.surfaces = surfaces          # callable -> widgets that act as the title bar
        self.controls = None
        window.custom_chrome = True
        window.setWindowFlags(window.windowFlags()|Qt.WindowType.FramelessWindowHint)
        self.hwnd = int(window.winId())
        style = user32.GetWindowLongPtrW(self.hwnd,-16)
        # WS_CAPTION | WS_THICKFRAME | WS_SYSMENU | WS_MINIMIZEBOX | WS_MAXIMIZEBOX: native snapping and animations
        user32.SetWindowLongPtrW(self.hwnd,-16,style|0x00C00000|0x00040000|0x00080000|0x00020000|0x00010000)
        margins = MARGINS(0,0,1,0)
        dwmapi.DwmExtendFrameIntoClientArea(wintypes.HWND(self.hwnd),ctypes.byref(margins))
        user32.SetWindowPos(wintypes.HWND(self.hwnd),None,0,0,0,0,0x0001|0x0002|0x0004|0x0020)  # FRAMECHANGED
        paint_frame(window,"nav")

    def maximized(self):
        return bool(user32.IsZoomed(wintypes.HWND(self.hwnd)))

    def local(self, lparam):
        """Window-relative logical position of the screen point packed in lParam."""
        x = ctypes.c_short(lparam & 0xFFFF).value
        y = ctypes.c_short((lparam>>16) & 0xFFFF).value
        rect = wintypes.RECT()
        user32.GetWindowRect(wintypes.HWND(self.hwnd),ctypes.byref(rect))
        ratio = self.window.devicePixelRatioF() or 1.0
        return (x-rect.left)/ratio,(y-rect.top)/ratio

    def hit(self, x, y):
        w = self.window
        if not self.maximized():
            edge = edge_hit(x,y,w.width(),w.height())
            if edge:
                return edge
        if self.controls is not None and self.controls.isVisible():
            button = self.controls.maximize
            corner = button.mapTo(w,button.rect().topLeft())
            if QRectF(corner.x(),corner.y(),button.width(),button.height()).contains(x,y):
                return HTMAXBUTTON
        from PySide6.QtCore import QPoint
        child = w.childAt(QPoint(int(x),int(y)))
        if child is not None and draggable(child,self.surfaces()):
            return HTCAPTION
        return HTCLIENT

    def native_event(self, event_type, message):
        if event_type!=b"windows_generic_MSG":
            return None
        msg = wintypes.MSG.from_address(int(message))
        if msg.message==WM_NCCALCSIZE:
            if msg.wParam and self.maximized():
                # A maximised window overhangs the monitor by its frame; pull the client area back inside.
                dpi = user32.GetDpiForWindow(wintypes.HWND(self.hwnd)) or 96
                fx = user32.GetSystemMetricsForDpi(32,dpi)+user32.GetSystemMetricsForDpi(92,dpi)
                fy = user32.GetSystemMetricsForDpi(33,dpi)+user32.GetSystemMetricsForDpi(92,dpi)
                params = NCCALCSIZE_PARAMS.from_address(msg.lParam)
                params.rgrc[0].left += fx
                params.rgrc[0].right -= fx
                params.rgrc[0].top += fy
                params.rgrc[0].bottom -= fy
            return True,0
        if msg.message==WM_NCHITTEST:
            code = self.hit(*self.local(msg.lParam))
            if self.controls is not None:
                self.controls.maximize.set_hover(code==HTMAXBUTTON)
            return (True,code) if code!=HTCLIENT else None
        # The maximise button answers as HTMAXBUTTON so Windows 11 shows Snap Layouts; handle its clicks here.
        if msg.message in (WM_NCLBUTTONDOWN,WM_NCLBUTTONUP) and msg.wParam==HTMAXBUTTON and self.controls is not None:
            button = self.controls.maximize
            if msg.message==WM_NCLBUTTONDOWN:
                button.down = True
                button.update()
            else:
                button.down = False
                self.controls.toggle()
            return True,0
        if msg.message==WM_NCMOUSELEAVE and self.controls is not None:
            self.controls.maximize.down = False
            self.controls.maximize.set_hover(False)
        return None


def install(window, surfaces, custom=True):
    """Custom chrome on a Windows desktop; returns the Frameless helper or None (then native frames are coloured)."""
    app = QApplication.instance()
    if app is not None and not getattr(app,"_frame_painter",None):
        app._frame_painter = FramePainter(app)
        app.installEventFilter(app._frame_painter)
    if not custom or not native():
        return None
    try:
        return Frameless(window,surfaces)
    except (OSError,AttributeError):
        return None

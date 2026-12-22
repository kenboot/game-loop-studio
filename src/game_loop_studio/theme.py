"""界面主题：多套皮肤的颜色令牌、全局样式表、线性图标和状态色调。

所有界面颜色都从 T 取。切换主题时 T 被原地更新，再重新套用样式表；按需绘制的部件（导航、画布、
提示气泡等）下次绘制就会用上新颜色，创建时取色的部件由窗口的 retheme() 刷新。"""
import hashlib
import tempfile
from functools import lru_cache
from pathlib import Path
from string import Template

from PySide6.QtCore import QByteArray,QRectF,Qt
from PySide6.QtGui import QColor,QIcon,QImage,QLinearGradient,QPainter,QPalette,QPen,QPixmap

# ---------- skins ----------

_BASE = {"r_sm":6,"r_md":8,"r_lg":12,"heading":"sans","dark":False,"close_hover":"#c42b1c"}

THEMES = {
    "clay":{**_BASE,"label":"陶土","about":"暖白纸面配陶土橙，温和安静，适合长时间阅读",
        "bg":"#f7f5ef","surface":"#ffffff","surface2":"#fbfaf6","sunken":"#f0ede4","border":"#e6e1d6","border2":"#d7d0c2",
        "border_hover":"#bfb6a5","divider":"#efebe2","pressed":"#e9e4d8","row_hover":"#faf7f1",
        "text":"#2a2824","text2":"#57524a","muted":"#8a8478","disabled":"#b3ac9f",
        "accent":"#c96442","accent_h":"#d4734f","accent_p":"#b0553a","accent_s":"#f7e7df","accent_t":"#8f3f24",
        "on_accent":"#ffffff","accent_disabled":"#e8bca9",
        "nav":"#efece3","nav2":"#ebe7dc","nav_border":"#e2ddd1","nav_text":"#4b463e","nav_dim":"#9a9385",
        "nav_active":"#2a2824","nav_sel":"#e2ddd0","nav_hover":"#e8e4d9","nav_accent":"#c96442",
        "info":"#3a6ea5","info_s":"#e8f0f8","info_b":"#b5cce4","info_t":"#28507a",
        "warn":"#b7791f","warn_s":"#fbf1de","warn_b":"#edcf94","warn_t":"#7a4e0e",
        "danger":"#c0453b","danger_s":"#fbeae7","ok":"#3f8f5f","ok_s":"#e6f2ea","gray":"#9a9385","gray_s":"#f0ede4",
        "scroll":"#d8d2c5","scroll_hover":"#b8af9f","toast":"#2f2c27","toast_text":"#f7f5ef","toast_ok":"#e9a283",
        "canvas":"#f3f0e8","canvas_dot":"#ddd6c8","node":"#ffffff","badge":"#c96442","badge_text":"#ffffff",
        "logo1":"#d9805f","logo2":"#b0553a","logo_mark":"#fdf3ec","heading":"serif","r_md":9,"r_lg":14},
    "pine":{**_BASE,"label":"松石","about":"深松绿侧栏配薄荷点缀，沉稳清爽",
        "bg":"#f2f4f1","surface":"#ffffff","surface2":"#f8faf8","sunken":"#edf1ed","border":"#dfe6e1","border2":"#cbd6cf",
        "border_hover":"#a9bcb3","divider":"#eef2ef","pressed":"#e2e9e3","row_hover":"#f4f8f5",
        "text":"#1c2e2a","text2":"#4b605a","muted":"#74867f","disabled":"#9aa8a2",
        "accent":"#167a62","accent_h":"#1b8c71","accent_p":"#0f5f4c","accent_s":"#e2f2eb","accent_t":"#0e4f40",
        "on_accent":"#ffffff","accent_disabled":"#9cc5b8",
        "nav":"#11342e","nav2":"#0c2824","nav_border":"#0c2824","nav_text":"#b6cec6","nav_dim":"#6f9389",
        "nav_active":"#ffffff","nav_sel":"#2a4b45","nav_hover":"#1b3e38","nav_accent":"#5fd6a7",
        "info":"#2b6cb0","info_s":"#e8f0fa","info_b":"#a9c7e8","info_t":"#1d4f7a",
        "warn":"#b6720a","warn_s":"#fff5e2","warn_b":"#efc982","warn_t":"#7a4b00",
        "danger":"#c2413f","danger_s":"#fdeceb","ok":"#1e9a68","ok_s":"#e3f5ec","gray":"#8a9a94","gray_s":"#edf1ed",
        "scroll":"#c9d3ce","scroll_hover":"#9fb1a9","toast":"#1b302b","toast_text":"#eef6f2","toast_ok":"#5fd6a7",
        "canvas":"#eef2ef","canvas_dot":"#cdd8d2","node":"#ffffff","badge":"#f0a92e","badge_text":"#2b1d00",
        "logo1":"#1d9a78","logo2":"#0f5645","logo_mark":"#dbf6e8"},
    "night":{**_BASE,"label":"夜航","about":"深色炭灰配暖橙，夜间与暗光环境更护眼",
        "bg":"#262624","surface":"#2f2f2c","surface2":"#2b2b28","sunken":"#363632","border":"#3d3d39","border2":"#4a4a45",
        "border_hover":"#5e5e57","divider":"#363632","pressed":"#3e3e3a","row_hover":"#34342f",
        "text":"#eceae3","text2":"#c7c3b8","muted":"#9c978c","disabled":"#6e6a62",
        "accent":"#d97757","accent_h":"#e2876a","accent_p":"#c2654a","accent_s":"#4a3129","accent_t":"#f2b49e",
        "on_accent":"#ffffff","accent_disabled":"#6b4a3e",
        "nav":"#1f1e1d","nav2":"#1c1b1a","nav_border":"#151514","nav_text":"#bdb8ad","nav_dim":"#7d786e",
        "nav_active":"#f2f0ea","nav_sel":"#34332f","nav_hover":"#2a2927","nav_accent":"#d97757",
        "info":"#7fb0e3","info_s":"#26323f","info_b":"#3e5670","info_t":"#b9d4f1",
        "warn":"#e0a84f","warn_s":"#3a3022","warn_b":"#6b5530","warn_t":"#f0cb8e",
        "danger":"#e57a6e","danger_s":"#40282a","ok":"#6cc191","ok_s":"#22362b","gray":"#8e897f","gray_s":"#363632",
        "scroll":"#4a4a45","scroll_hover":"#64645d","toast":"#eceae3","toast_text":"#262624","toast_ok":"#c2654a",
        "canvas":"#232321","canvas_dot":"#3a3a36","node":"#2f2f2c","badge":"#d97757","badge_text":"#ffffff",
        "logo1":"#e08a6a","logo2":"#b8573a","logo_mark":"#fff1ea","dark":True,"r_md":9,"r_lg":14},
    "mist":{**_BASE,"label":"海雾","about":"冷灰蓝底配深海侧栏，清晰利落",
        "bg":"#f2f4f7","surface":"#ffffff","surface2":"#f8f9fb","sunken":"#ebeef3","border":"#dde2ea","border2":"#cbd2dd",
        "border_hover":"#a9b4c5","divider":"#edf0f4","pressed":"#e1e6ee","row_hover":"#f5f7fa",
        "text":"#1e2633","text2":"#4a5568","muted":"#7a8597","disabled":"#aab2bf",
        "accent":"#3d6fd9","accent_h":"#4f7fe3","accent_p":"#2f5dc0","accent_s":"#e7eefc","accent_t":"#24489a",
        "on_accent":"#ffffff","accent_disabled":"#a9c0ef",
        "nav":"#1c2738","nav2":"#162030","nav_border":"#131c2a","nav_text":"#b4c0d3","nav_dim":"#6f7e95",
        "nav_active":"#ffffff","nav_sel":"#2e3d55","nav_hover":"#243247","nav_accent":"#7fa6f5",
        "info":"#3d6fd9","info_s":"#e7eefc","info_b":"#b3c8f2","info_t":"#24489a",
        "warn":"#b7791f","warn_s":"#fdf3e0","warn_b":"#ecd096","warn_t":"#7a4e0e",
        "danger":"#d04a4a","danger_s":"#fcebeb","ok":"#2f9466","ok_s":"#e4f4ec","gray":"#8792a3","gray_s":"#ebeef3",
        "scroll":"#cbd2dd","scroll_hover":"#a3aebe","toast":"#1c2738","toast_text":"#eef2f8","toast_ok":"#7fa6f5",
        "canvas":"#eef1f5","canvas_dot":"#cfd6e0","node":"#ffffff","badge":"#f5a524","badge_text":"#2b1d00",
        "logo1":"#5b8af0","logo2":"#2c55b3","logo_mark":"#eef3ff"},
    "paper":{**_BASE,"label":"宣纸","about":"米白宣纸、墨色按钮与朱砂点睛，素净古雅",
        "bg":"#f6f3ea","surface":"#fdfbf6","surface2":"#f9f6ee","sunken":"#efeae0","border":"#e2dbcc","border2":"#cfc6b4",
        "border_hover":"#a89e8a","divider":"#ece6da","pressed":"#e7e0d2","row_hover":"#f8f5ed",
        "text":"#1f1d1a","text2":"#4e4a43","muted":"#857e72","disabled":"#b4ac9e",
        "accent":"#2b2925","accent_h":"#45423c","accent_p":"#141311","accent_s":"#ece7dc","accent_t":"#1f1d1a",
        "on_accent":"#f6f3ea","accent_disabled":"#b9b2a4",
        "nav":"#f0ebdf","nav2":"#ebe5d7","nav_border":"#e0d8c7","nav_text":"#4e4a43","nav_dim":"#9a9283",
        "nav_active":"#1f1d1a","nav_sel":"#e3dccc","nav_hover":"#e9e3d5","nav_accent":"#b5402e",
        "info":"#46627f","info_s":"#e9eef3","info_b":"#bccbd9","info_t":"#2f455c",
        "warn":"#a9782a","warn_s":"#f8f0df","warn_b":"#e2cc9c","warn_t":"#6e4c14",
        "danger":"#b5402e","danger_s":"#f8e8e3","ok":"#4c7a55","ok_s":"#e7efe6","gray":"#958d7f","gray_s":"#efeae0",
        "scroll":"#d6cebd","scroll_hover":"#b2a891","toast":"#2b2925","toast_text":"#f6f3ea","toast_ok":"#e58c7a",
        "canvas":"#f2eee4","canvas_dot":"#dcd4c3","node":"#fdfbf6","badge":"#b5402e","badge_text":"#ffffff",
        "logo1":"#3a3732","logo2":"#1a1917","logo_mark":"#f3d9cf","heading":"serif","r_sm":3,"r_md":5,"r_lg":8},
}
DEFAULT = "clay"
AUTO = "auto"   # follow the system's light / dark setting: clay by day, night by night

T = dict(THEMES[DEFAULT])
current = DEFAULT
chosen = DEFAULT


def names():
    return list(THEMES)


def system_dark():
    try:
        from PySide6.QtGui import QGuiApplication
        hints = QGuiApplication.styleHints()
        return hints.colorScheme()==Qt.ColorScheme.Dark
    except (AttributeError,RuntimeError):
        return False


def resolve(name):
    if name==AUTO:
        return "night" if system_dark() else "clay"
    return name if name in THEMES else DEFAULT


def set_theme(name):
    """Make `name` (a skin key or "auto") current. T is updated in place so every module sees it."""
    global current,chosen
    chosen = name if name==AUTO or name in THEMES else DEFAULT
    current = resolve(chosen)
    T.clear()
    T.update(THEMES[current])
    return current


def route_color(route):
    return T["ok"] if route=="PASS" else T["warn"]


# Status words shown in tables → tone. Matched by substring, first hit wins.
TONES = (
    (("已阻塞","执行失败","需要登录","服务商限流","异常","未通过"),"danger"),
    (("需决定","需配置","等候冷却","等候额度","待恢复","返修","备用","需留意","等待超时"),"warn"),
    (("运行中","执行中","待派单","规划中"),"info"),
    (("已完成","可派单","主力","通过","正常","已回件","已确认"),"ok"),
    (("等待","冻结","停用","草稿","已放弃","已中断"),"gray"),
)


def tone(text):
    for words,name in TONES:
        if any(w in text for w in words):
            return name
    return None


# ---------- fonts ----------

SANS = ("Microsoft YaHei UI","Segoe UI")
SERIF = ("Noto Serif SC","Source Han Serif SC","Source Han Serif CN","Songti SC","Georgia")


@lru_cache(maxsize=4)
def _installed():
    try:
        from PySide6.QtGui import QFontDatabase
        return frozenset(QFontDatabase.families())
    except RuntimeError:
        return frozenset()


def heading_family():
    if T.get("heading")=="serif":
        found = next((f for f in SERIF if f in _installed()),None)
        if found:
            return found
    return SANS[0]


# ---------- icons ----------

# 24px line icons (stroke only); drawn for this app.
ICONS = {
    "request":'<path d="M12 4v11"/><path d="M7.5 10.5L12 15l4.5-4.5"/><path d="M4 17v2.5h16V17"/>',
    "results":'<rect x="4" y="4" width="16" height="16" rx="2.5"/><path d="M8 12.5l2.8 2.8L16.5 9"/>',
    "board":'<rect x="3" y="4" width="18" height="16" rx="2.5"/><path d="M9 4v16M15 4v16"/>',
    "decision":'<path d="M6 16v-5a6 6 0 0 1 12 0v5l2 2H4z"/><path d="M10 20.5a2 2 0 0 0 4 0"/>',
    "flow":'<circle cx="6" cy="6" r="2.5"/><circle cx="18" cy="12" r="2.5"/><circle cx="6" cy="18" r="2.5"/><path d="M8.3 7.2l7.4 3.6M8.3 16.8l7.4-3.6"/>',
    "workers":'<circle cx="9" cy="8" r="3.2"/><path d="M3 20a6 6 0 0 1 12 0"/><circle cx="17" cy="9" r="2.4"/><path d="M16 14.2a5 5 0 0 1 5 5.3"/>',
    "health":'<path d="M3 12h4l2.5-6 5 12 2.5-6h4"/>',
    "settings":'<path d="M4 6h9M17 6h3M4 12h3M11 12h9M4 18h11M19 18h1"/><circle cx="15" cy="6" r="2"/><circle cx="9" cy="12" r="2"/><circle cx="17" cy="18" r="2"/>',
    "report":'<path d="M7 3h7l5 5v13H7z"/><path d="M14 3v5h5M10 13h6M10 17h6"/>',
    "insights":'<path d="M4 20h16"/><path d="M7 16v-5M12 16V6M17 16v-8"/>',
    "guide":'<path d="M5 4.5A1.5 1.5 0 0 1 6.5 3H19v15H6.5A1.5 1.5 0 0 0 5 19.5z"/><path d="M5 19.5A1.5 1.5 0 0 0 6.5 21H19M9 7h6"/>',
    "collapse":'<path d="M14.5 6l-6 6 6 6"/>',
    "expand":'<path d="M9.5 6l6 6-6 6"/>',
    "down":'<path d="M6 9l6 6 6-6"/>',
    "up":'<path d="M6 15l6-6 6 6"/>',
    "check":'<path d="M5 12.5l4.5 4.5L19 7.5"/>',
    "bell":'<path d="M6 16v-5a6 6 0 0 1 12 0v5l2 2H4z"/><path d="M10 20.5a2 2 0 0 0 4 0"/>',
    "info":'<circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7.5v.5"/>',
    "alert":'<path d="M12 3l9.5 17h-19z"/><path d="M12 10v4.5M12 17.5v.5"/>',
    "palette":'<path d="M12 3a9 9 0 1 0 0 18c1.2 0 1.8-.9 1.4-1.9-.5-1.2.3-2.1 1.5-2.1H17a4 4 0 0 0 4-4c0-5.5-4-10-9-10z"/>'
              '<circle cx="7.5" cy="11" r="1"/><circle cx="10.5" cy="7" r="1"/><circle cx="15" cy="7.5" r="1"/>',
    "win_min":'<path d="M6.5 12h11"/>',
    "win_max":'<rect x="6.5" y="6.5" width="11" height="11" rx="1.2"/>',
    "win_restore":'<rect x="6" y="8.5" width="9.5" height="9.5" rx="1.2"/><path d="M9 8.5V7.2c0-.7.5-1.2 1.2-1.2h6.6c.7 0 1.2.5 1.2 1.2v6.6c0 .7-.5 1.2-1.2 1.2h-1.3"/>',
    "win_close":'<path d="M7 7l10 10M17 7L7 17"/>',
    "spark":'<path d="M12 3l1.9 5.6L19.5 10l-5.6 1.9L12 17.5l-1.9-5.6L4.5 10l5.6-1.4z"/><path d="M18.5 15.5l.8 2.2 2.2.8-2.2.8-.8 2.2-.8-2.2-2.2-.8 2.2-.8z"/>',
}


def svg(name, color, width=1.8):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{color}" '
            f'stroke-width="{width}" stroke-linecap="round" stroke-linejoin="round">{ICONS[name]}</svg>')


@lru_cache(maxsize=512)
def pixmap(name, color, size=20, width=1.8, ratio=2.0):
    from PySide6.QtSvg import QSvgRenderer
    pix = QPixmap(int(size*ratio),int(size*ratio))
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    QSvgRenderer(QByteArray(svg(name,color,width).encode())).render(painter,QRectF(0,0,pix.width(),pix.height()))
    painter.end()
    pix.setDevicePixelRatio(ratio)
    return pix


def icon(name, color=None, size=20):
    return QIcon(pixmap(name,color or T["text2"],size))


@lru_cache(maxsize=64)
def dot(color, size=10):
    pix = QPixmap(size*2,size*2)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(color))
    painter.drawEllipse(QRectF(size*0.5,size*0.5,size,size))
    painter.end()
    pix.setDevicePixelRatio(2)
    return QIcon(pix)


def logo_image(size=64, colors=None):
    """The app logo: a looping arrow on a tile in the current skin's colours. Works without a QApplication."""
    first,second,mark = colors or (T["logo1"],T["logo2"],T["logo_mark"])
    image = QImage(size,size,QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(size/64,size/64)
    painter.setPen(Qt.PenStyle.NoPen)
    gradient = QLinearGradient(0,0,64,64)
    gradient.setColorAt(0,QColor(first))
    gradient.setColorAt(1,QColor(second))
    painter.setBrush(gradient)
    painter.drawRoundedRect(0,0,64,64,16,16)
    painter.setPen(QPen(QColor(mark),6,Qt.PenStyle.SolidLine,Qt.PenCapStyle.RoundCap))
    painter.drawArc(13,13,38,38,50*16,270*16)
    painter.drawLine(43,12,47,19)
    painter.drawLine(47,19,39,20)
    painter.end()
    return image


def asset_dir():
    """QSS can only reference image files, so the few glyphs it needs are written once per skin to a cache folder."""
    glyphs = {"down":("down",T["muted"],2.2),"up":("up",T["muted"],2.2),"check":("check",T["on_accent"],3.0)}
    digest = hashlib.sha1(repr(sorted(glyphs.items())).encode()).hexdigest()[:10]
    folder = Path(tempfile.gettempdir())/f"game-loop-studio-ui-{digest}"
    folder.mkdir(exist_ok=True)
    for file,(name,color,width) in glyphs.items():
        target = folder/f"{file}.svg"
        if not target.is_file():
            target.write_text(svg(name,color,width),"utf-8")
    return folder.as_posix()


STYLE = Template("""
* {font-family:"Microsoft YaHei UI","Segoe UI";font-size:10pt;color:$text}
QMainWindow,QDialog {background:$bg}
QWidget#root,QWidget#content,QWidget#topbar {background:$bg}
QLabel {background:transparent}
QLabel#brand {font-family:"$heading";font-size:12pt;font-weight:700;color:$nav_active}
QLabel#heading {font-family:"$heading";font-size:17pt;font-weight:700;color:$text}
QLabel#muted {color:$muted}
QLabel#section {color:$text2;font-weight:600}
QLabel#metricLabel {color:$muted;font-size:9pt}
QLabel#number {font-family:"$heading";font-size:21pt;font-weight:700;color:$text}
QLabel#navGroup {color:$nav_dim;font-size:8pt;font-weight:700;padding:14px 0 4px 18px}
QLabel#toastText {color:$toast_text}
QLabel#statusText {color:$text2}
QLabel#error {color:$danger}

QFrame#sidebar {background:qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 $nav,stop:1 $nav2);border:0;border-right:1px solid $nav_border}
QToolButton#navToggle {background:transparent;border:0;border-radius:${r_md}px;padding:6px}
QToolButton#navToggle:hover {background:$nav_hover}
QFrame#metric {background:$surface;border:1px solid $border;border-radius:${r_lg}px}
QFrame#metric:hover {border-color:$accent}
QFrame#metric[alert="true"] {background:$warn_s;border-color:$warn_b}
QFrame#actionPanel {background:$surface;border:1px solid $border;border-left:4px solid $accent;border-radius:${r_md}px}
QFrame#actionPanel[ready="true"] {background:$warn_s;border-color:$warn_b;border-left:4px solid $warn}
QFrame#statusChip {background:$surface;border:1px solid $border;border-radius:14px}
QFrame#toast {background:$toast;border-radius:${r_lg}px}
QFrame#card {background:$surface;border:1px solid $border;border-radius:${r_lg}px}

QPushButton {background:$surface;border:1px solid $border2;border-radius:${r_md}px;padding:7px 14px;color:$text}
QPushButton:hover {background:$sunken;border-color:$border_hover}
QPushButton:pressed {background:$pressed}
QPushButton:focus {border-color:$accent}
QPushButton:disabled {color:$disabled;background:$surface2;border-color:$border}
QPushButton#primary {background:$accent;color:$on_accent;border:1px solid $accent;font-weight:600}
QPushButton#assistantButton {background:$accent;color:$on_accent;border:1px solid $accent;border-radius:10px;
    padding:9px 12px;font-weight:600;text-align:left}
QPushButton#assistantButton:hover {background:$accent_h;border-color:$accent_h}
QFrame#assistantPanel {background:$surface;border-left:1px solid $border}
QLabel#assistantTitle {font-size:15px;font-weight:700;color:$text}
QPushButton#promptChip {background:$surface2;border:1px solid $border;border-radius:13px;padding:4px 10px;color:$text2;text-align:left}
QPushButton#promptChip:hover {border-color:$accent;color:$accent_t}
QPushButton#primary:hover {background:$accent_h;border-color:$accent_h}
QPushButton#primary:pressed {background:$accent_p}
QPushButton#primary:focus {border-color:$accent_p}
QPushButton#primary:disabled {background:$accent_disabled;border-color:$accent_disabled;color:$on_accent}
QPushButton#warning {background:$warn_s;color:$warn_t;border:1px solid $warn_b;text-align:left;padding:8px 13px}
QPushButton#warning:hover {border-color:$warn}
QPushButton#info {background:$info_s;color:$info_t;border:1px solid $info_b;text-align:left;padding:8px 13px}
QPushButton#info:hover {border-color:$info}
QPushButton#chip {background:$surface;border:1px solid $border;border-radius:13px;padding:5px 12px 5px 9px;color:$text2}
QPushButton#chip:hover {border-color:$accent;background:$surface}
QPushButton#chip[compact="true"] {padding:5px 7px}

QToolButton {background:$surface;border:1px solid $border2;border-radius:${r_md}px;padding:7px 12px;color:$text}
QToolButton:hover {background:$sunken}
QToolButton[popupMode="2"] {padding-right:28px}
QToolButton::menu-indicator {image:url($assets/down.svg);subcontrol-origin:padding;subcontrol-position:center right;right:9px;width:11px;height:11px}

QLineEdit,QComboBox,QSpinBox,QDoubleSpinBox,QPlainTextEdit,QTextEdit,QDateTimeEdit {background:$surface;border:1px solid $border2;
    border-radius:${r_md}px;padding:6px 9px;color:$text;selection-background-color:$accent_s;selection-color:$accent_t}
QLineEdit:hover,QComboBox:hover,QSpinBox:hover,QDoubleSpinBox:hover,QPlainTextEdit:hover,QTextEdit:hover {border-color:$border_hover}
QLineEdit:focus,QComboBox:focus,QSpinBox:focus,QDoubleSpinBox:focus,QPlainTextEdit:focus,QTextEdit:focus {border:1px solid $accent}
QLineEdit:disabled,QComboBox:disabled,QSpinBox:disabled,QDoubleSpinBox:disabled {background:$surface2;color:$disabled}
QComboBox {padding-right:28px}
QComboBox::drop-down {subcontrol-origin:padding;subcontrol-position:center right;width:26px;border:0}
QComboBox::down-arrow {image:url($assets/down.svg);width:12px;height:12px}
QComboBox::down-arrow:on {top:1px}
QComboBox QAbstractItemView {background:$surface;color:$text;border:1px solid $border;border-radius:${r_md}px;padding:4px;outline:0;
    selection-background-color:$accent_s;selection-color:$accent_t}
QSpinBox,QDoubleSpinBox {padding-right:24px}
QSpinBox::up-button,QDoubleSpinBox::up-button {subcontrol-origin:border;subcontrol-position:top right;width:22px;border:0;margin:2px 2px 0 0}
QSpinBox::down-button,QDoubleSpinBox::down-button {subcontrol-origin:border;subcontrol-position:bottom right;width:22px;border:0;margin:0 2px 2px 0}
QSpinBox::up-button:hover,QSpinBox::down-button:hover,QDoubleSpinBox::up-button:hover,QDoubleSpinBox::down-button:hover {background:$sunken;border-radius:4px}
QSpinBox::up-arrow,QDoubleSpinBox::up-arrow {image:url($assets/up.svg);width:10px;height:10px}
QSpinBox::down-arrow,QDoubleSpinBox::down-arrow {image:url($assets/down.svg);width:10px;height:10px}

QCheckBox,QRadioButton {spacing:8px;background:transparent;color:$text}
QCheckBox::indicator,QRadioButton::indicator {width:16px;height:16px;border:1px solid $border2;background:$surface}
QCheckBox::indicator {border-radius:4px}
QRadioButton::indicator {border-radius:8px}
QCheckBox::indicator:hover,QRadioButton::indicator:hover {border-color:$accent}
QCheckBox::indicator:checked {background:$accent;border-color:$accent;image:url($assets/check.svg)}
QRadioButton::indicator:checked {background:qradialgradient(cx:0.5,cy:0.5,radius:0.5,fx:0.5,fy:0.5,stop:0 $on_accent,stop:0.35 $on_accent,stop:0.45 $accent,stop:1 $accent);border-color:$accent}
QCheckBox::indicator:disabled {background:$surface2;border-color:$border}

QTextBrowser,QListWidget,QTreeWidget {background:$surface;color:$text;border:1px solid $border;border-radius:${r_lg}px;padding:6px}
QListWidget,QTreeWidget {outline:0}
QListWidget::item {padding:7px 9px;border-radius:${r_sm}px;margin:1px 0}
QListWidget::item:hover,QTreeWidget::item:hover {background:$sunken}
QListWidget::item:selected {background:$accent_s;color:$accent_t;font-weight:600}
QTreeWidget::item {padding:5px 3px;border-radius:${r_sm}px;min-height:20px}
QTreeWidget::item:selected {background:$accent_s;color:$accent_t}

QTableWidget,QTableView {background:$surface;color:$text;border:1px solid $border;border-radius:${r_lg}px;gridline-color:transparent;
    selection-background-color:$accent_s;selection-color:$accent_t;outline:0}
QTableWidget::item,QTableView::item {padding:0 8px;border-bottom:1px solid $divider}
QTableWidget::item:hover,QTableView::item:hover {background:$row_hover}
QHeaderView {background:transparent;border:0}
QHeaderView::section {background:$surface;color:$muted;border:0;border-bottom:1px solid $border;padding:9px 8px;font-size:9pt;font-weight:600}
QTableCornerButton::section {background:$surface;border:0}

QTabWidget#pages::pane {border:0;background:transparent}
QTabWidget::pane {border:1px solid $border;background:$surface;border-radius:${r_md}px;top:-1px}
QTabBar {background:transparent}
QTabBar::tab {background:transparent;border:0;border-bottom:2px solid transparent;padding:9px 15px;color:$muted}
QTabBar::tab:hover {color:$text}
QTabBar::tab:selected {border-bottom:2px solid $accent;color:$accent_t;font-weight:600}

QScrollBar:vertical {background:transparent;width:11px;margin:3px 2px}
QScrollBar:horizontal {background:transparent;height:11px;margin:2px 3px}
QScrollBar::handle:vertical {background:$scroll;border-radius:3px;min-height:32px;margin:0 2px}
QScrollBar::handle:horizontal {background:$scroll;border-radius:3px;min-width:32px;margin:2px 0}
QScrollBar::handle:hover {background:$scroll_hover}
QScrollBar::add-line,QScrollBar::sub-line {width:0;height:0;border:0}
QScrollBar::add-page,QScrollBar::sub-page {background:transparent}

QMenu {background:$surface;color:$text;border:1px solid $border;border-radius:${r_md}px;padding:5px}
QMenu::item {padding:7px 24px 7px 12px;border-radius:${r_sm}px;background:transparent;color:$text}
QMenu::item:selected {background:$accent_s;color:$accent_t}
QMenu::item:disabled {color:$disabled}
QMenu::separator {height:1px;background:$border;margin:4px 8px}
QToolTip {background:$toast;color:$toast_text;border:0;padding:6px 9px}

QSplitter::handle {background:transparent}
QSplitter::handle:horizontal {width:10px}
QSplitter::handle:vertical {height:10px}
QStatusBar {background:$surface2;border-top:1px solid $border;color:$muted}
QStatusBar QLabel {color:$muted}
QStatusBar::item {border:0}
QProgressBar {background:$sunken;border:0;border-radius:3px;height:6px;text-align:center;color:transparent}
QProgressBar::chunk {background:$accent;border-radius:3px}
QGroupBox {background:$surface;border:1px solid $border;border-radius:${r_md}px;margin-top:16px;padding:12px 10px 10px 10px}
QGroupBox::title {subcontrol-origin:margin;left:12px;padding:0 4px;color:$text2;font-weight:600}
QGraphicsView {border:1px solid $border;border-radius:${r_lg}px;background:$canvas}
QScrollArea {background:transparent;border:0}
QScrollArea > QWidget > QWidget {background:transparent}
QDialogButtonBox QPushButton {min-width:72px}
""")


def stylesheet():
    values = {k:v for k,v in T.items() if not isinstance(v,bool)}
    values["heading"] = heading_family()
    return STYLE.substitute(values,assets=asset_dir())


def translate(app):
    """Chinese text for Qt's own buttons and dialogs (OK / Cancel / Save …), once per application."""
    if getattr(app,"_gls_translator",None):
        return
    from PySide6.QtCore import QLibraryInfo,QTranslator
    translator = QTranslator(app)
    folder = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
    if translator.load("qtbase_zh_CN",folder):
        app.installTranslator(translator)
        app._gls_translator = translator


def apply(app):
    """Palette + stylesheet for the whole application (dialogs, menus and tooltips included)."""
    translate(app)
    palette = app.palette()
    for role,key in ((QPalette.ColorRole.Window,"bg"),(QPalette.ColorRole.Base,"surface"),
                     (QPalette.ColorRole.AlternateBase,"surface2"),(QPalette.ColorRole.Text,"text"),
                     (QPalette.ColorRole.WindowText,"text"),(QPalette.ColorRole.ButtonText,"text"),
                     (QPalette.ColorRole.Button,"surface"),(QPalette.ColorRole.Highlight,"accent_s"),
                     (QPalette.ColorRole.HighlightedText,"accent_t"),(QPalette.ColorRole.Link,"accent"),
                     (QPalette.ColorRole.ToolTipBase,"toast"),(QPalette.ColorRole.ToolTipText,"toast_text"),
                     (QPalette.ColorRole.PlaceholderText,"muted"),(QPalette.ColorRole.BrightText,"on_accent"),
                     (QPalette.ColorRole.Mid,"border2"),(QPalette.ColorRole.Dark,"border_hover"),
                     (QPalette.ColorRole.Light,"surface"),(QPalette.ColorRole.Midlight,"sunken")):
        palette.setColor(role,QColor(T[key]))
    palette.setColor(QPalette.ColorGroup.Disabled,QPalette.ColorRole.Text,QColor(T["disabled"]))
    palette.setColor(QPalette.ColorGroup.Disabled,QPalette.ColorRole.WindowText,QColor(T["disabled"]))
    palette.setColor(QPalette.ColorGroup.Disabled,QPalette.ColorRole.ButtonText,QColor(T["disabled"]))
    app.setPalette(palette)
    sheet = stylesheet()
    if app.styleSheet()!=sheet:
        app.setStyleSheet(sheet)

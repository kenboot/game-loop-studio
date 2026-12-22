import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication

from game_loop_studio import motion,theme
from game_loop_studio.widgets import table,tint

ROOT = Path(__file__).resolve().parents[1]


def settle(app, seconds=0.9):
    end = time.monotonic()+seconds
    while time.monotonic()<end:
        app.processEvents()
        time.sleep(0.01)


class ThemeMotionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        (ROOT/".test-runs").mkdir(exist_ok=True)

    def tearDown(self):
        motion.set_enabled(True)

    def test_stylesheet_resolves_every_token_and_glyph(self):
        sheet = theme.stylesheet()
        self.assertNotIn("$",sheet)
        for name in ("down","up","check"):
            self.assertTrue(Path(theme.asset_dir(),name+".svg").is_file())
        self.assertFalse(theme.pixmap("board",theme.T["accent"]).isNull())

    def test_status_words_get_a_tone(self):
        self.assertEqual(theme.tone("已阻塞"),"danger")
        self.assertEqual(theme.tone("需决定"),"warn")
        self.assertEqual(theme.tone("运行中"),"info")
        self.assertEqual(theme.tone("已完成"),"ok")
        self.assertEqual(theme.tone("等待前置"),"gray")
        self.assertIsNone(theme.tone("—"))
        t = table(["编号","状态"])
        t.setRowCount(1)
        from PySide6.QtWidgets import QTableWidgetItem
        t.setItem(0,1,QTableWidgetItem("已阻塞"))
        tint(t,1)
        self.assertEqual(t.item(0,1).foreground().color().name(),theme.T["danger"])

    def test_rolling_number_reports_its_target_at_once(self):
        label = motion.CountLabel("0")
        label.show()
        label.setText("12")
        self.assertEqual(label.text(),"12")
        settle(self.app)
        self.assertEqual(label.text(),"12")
        motion.set_enabled(False)
        label.setText("3")
        self.assertEqual(label.text(),"3")

    def test_expand_shows_immediately_and_restores_height(self):
        from PySide6.QtTest import QSignalSpy
        from PySide6.QtWidgets import QFrame,QLabel,QVBoxLayout,QWidget
        host = QWidget()
        box = QVBoxLayout(host)
        panel = QFrame()
        QVBoxLayout(panel).addWidget(QLabel("待处理"))
        panel.hide()
        box.addWidget(panel)
        host.show()
        motion.expand(panel)
        self.assertFalse(panel.isHidden())
        completed = QSignalSpy(panel._expand.finished)
        self.assertTrue(completed.wait(3000))
        self.assertEqual(panel.maximumHeight(),motion.QWIDGETSIZE_MAX)


class SkinTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def tearDown(self):
        theme.set_theme(theme.DEFAULT)
        theme.apply(self.app)

    def test_every_skin_is_complete(self):
        keys = set(theme.THEMES["clay"])
        for name,values in theme.THEMES.items():
            self.assertEqual(set(values),keys,f"{name} 缺少或多出颜色令牌")
            theme.set_theme(name)
            sheet = theme.stylesheet()
            self.assertNotIn("$",sheet,name)
            for key in ("text","bg","accent","surface"):
                self.assertTrue(QColor(values[key]).isValid(),(name,key))
        self.assertEqual(theme.set_theme("nonsense"),theme.DEFAULT)
        self.assertIn(theme.set_theme(theme.AUTO),("clay","night"))
        self.assertEqual(theme.chosen,theme.AUTO)

    def test_window_frame_hit_testing(self):
        from game_loop_studio import chrome
        self.assertEqual(chrome.edge_hit(1,1,800,600),chrome.HTTOPLEFT)
        self.assertEqual(chrome.edge_hit(799,300,800,600),chrome.HTRIGHT)
        self.assertEqual(chrome.edge_hit(400,598,800,600),chrome.HTBOTTOM)
        self.assertIsNone(chrome.edge_hit(400,300,800,600))
        from PySide6.QtWidgets import QLabel,QPushButton,QWidget,QHBoxLayout
        bar = QWidget()
        line = QHBoxLayout(bar)
        label,push = QLabel("项目"),QPushButton("开始派单")
        line.addWidget(label)
        line.addWidget(push)
        self.assertTrue(chrome.draggable(label,(bar,)))
        self.assertTrue(chrome.draggable(bar,(bar,)))
        self.assertFalse(chrome.draggable(push,(bar,)))
        self.assertFalse(chrome.draggable(QLabel("别处"),(bar,)))
        controls_parent = QWidget()
        controls = chrome.WindowControls(controls_parent)
        self.assertEqual(controls.maximize.kind,"max")


class ShellTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_sidebar_drives_pages_badges_and_collapses(self):
        from game_loop_studio.ui import Window
        with tempfile.TemporaryDirectory(dir=ROOT/".test-runs") as name:
            w = Window(Path(name))
            try:
                w.error = self.fail
                w.resize(1280,820)
                w.show()
                self.assertEqual(set(w.nav.buttons),set(range(w.tabs.count())))
                self.assertTrue(w.tabs.tabBar().isHidden())
                w.nav.buttons[3].click()
                self.assertEqual(w.tabs.currentIndex(),3)
                w.tabs.setCurrentIndex(1)
                self.assertTrue(w.nav.buttons[1].isChecked())
                w.nav.set_badge(1,4)
                self.assertEqual(w.nav.buttons[1].badge,4)
                self.assertIn("4 项",w.nav.buttons[1].accessibleName())
                w.resize(900,700)
                settle(self.app,0.5)
                self.assertTrue(w.nav.compact)
                self.assertTrue(w.brand.isHidden())
                w.nav.toggle.click()
                settle(self.app,0.5)
                self.assertFalse(w.nav.compact)
                w.resize(1000,700)
                self.assertFalse(w.nav.compact)  # the operator's choice wins over the width rule
                w.show_state("done")
                self.assertEqual((w.tabs.currentIndex(),w.filter.currentData()),(0,"DONE"))
                w.notice("已保存")
                self.assertFalse(w.toast.isHidden())
                self.assertEqual(w.toast.text.text(),"已保存")
                self.assertIn("已保存",w.statusBar().currentMessage())
                w.board.setRowCount(0)
                self.assertIn("没有匹配的工作项",w.board.empty)
            finally:
                w.close()

    def test_theme_switches_live_and_is_remembered(self):
        from game_loop_studio.ui import Window
        with tempfile.TemporaryDirectory(dir=ROOT/".test-runs") as name:
            w = Window(Path(name))
            try:
                w.error = self.fail
                self.assertEqual(theme.current,"clay")
                self.assertEqual(set(w.theme_cards),{*theme.names(),theme.AUTO})
                w.theme_cards["night"].click()
                self.assertEqual(theme.current,"night")
                self.assertIn(theme.THEMES["night"]["bg"],self.app.styleSheet())
                self.assertEqual(w.db.execute("SELECT value FROM settings WHERE key='ui_theme'").fetchone()[0],"night")
                self.assertTrue(w.theme_cards["night"].isChecked())
                self.assertIn("夜航",w.statusBar().currentMessage())
            finally:
                w.close()
            w = Window(Path(name))
            try:
                self.assertEqual(theme.current,"night")
                w.chrome_choice.setCurrentIndex(w.chrome_choice.findData("system"))   # saved as soon as it is picked
                self.assertEqual(w.db.execute("SELECT value FROM settings WHERE key='window_chrome'").fetchone()[0],"system")
            finally:
                w.close()
                theme.set_theme(theme.DEFAULT)
                theme.apply(self.app)

    def test_motion_setting_is_saved_and_applied(self):
        from game_loop_studio.ui import Window
        with tempfile.TemporaryDirectory(dir=ROOT/".test-runs") as name:
            w = Window(Path(name))
            try:
                w.error = self.fail
                w.motion_on.setChecked(False)       # saved as soon as it is unticked
                self.assertFalse(motion.enabled())
                self.assertEqual(w.db.execute("SELECT value FROM settings WHERE key='ui_motion'").fetchone()[0],"0")
            finally:
                w.close()
                motion.set_enabled(True)
            w = Window(Path(name))
            try:
                self.assertFalse(motion.enabled())
                self.assertFalse(w.motion_on.isChecked())
            finally:
                w.close()
                motion.set_enabled(True)


if __name__ == "__main__":
    unittest.main()

"""Layout regressions: at the narrowest window nothing is cut off and no settings page needs sideways scrolling."""
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from PySide6.QtWidgets import QAbstractButton,QApplication,QLabel,QScrollArea

ROOT = Path(__file__).resolve().parents[1]


def settle(app, seconds=0.3):
    end = time.monotonic()+seconds
    while time.monotonic()<end:
        app.processEvents()
        time.sleep(0.01)


class NarrowWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from game_loop_studio.ui import Window
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.w = Window(Path(tmp.name))
        self.addCleanup(self.w.close)
        self.w.error = self.fail
        self.w.show()
        self.w.resize(860,780)
        settle(self.app,0.5)

    def clipped(self, scope):
        bad = []
        for widget in scope.findChildren(QAbstractButton)+scope.findChildren(QLabel):
            if not widget.isVisible() or not widget.text() or isinstance(widget,QLabel) and (widget.wordWrap() or "<" in widget.text()):
                continue
            need = widget.fontMetrics().horizontalAdvance(max(widget.text().split("\n"),key=len))
            need += (24 if widget.icon().isNull() else 44) if isinstance(widget,QAbstractButton) else 0
            if widget.width()+2<need:
                bad.append(widget.text())
        return bad

    def test_top_bar_and_board_fit(self):
        w = self.w
        w.tabs.setCurrentIndex(0)
        settle(self.app)
        room = w.topbar.width()-22
        self.assertLessEqual(w.topbar_left.layout().minimumSize().width(),room)
        self.assertEqual(self.clipped(w.topbar_left),[])
        self.assertEqual(self.clipped(w.board_header),[])
        w.resize(1440,860)
        settle(self.app)
        self.assertTrue(all(lamp.text() for lamp in w.lamps.values()))   # wide again: labels come back
        self.assertFalse(w.board.isColumnHidden(1))

    def test_no_settings_page_scrolls_sideways(self):
        w = self.w
        w.tabs.setCurrentIndex(5)
        for title,leaf in w.settings.pages.items():
            w.settings.tree.setCurrentItem(leaf)
            settle(self.app,0.05)
            for area in w.settings.findChildren(QScrollArea):
                if area.isVisible() and area.widget() is not None:
                    self.assertLessEqual(area.widget().minimumSizeHint().width(),area.viewport().width()+2,title)
            self.assertEqual(self.clipped(w.settings.stack.currentWidget()),[],title)


if __name__ == "__main__":
    unittest.main()

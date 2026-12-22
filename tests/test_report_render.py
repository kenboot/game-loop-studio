"""Work report rendering: Markdown emphasis shows as bold, never as raw asterisks."""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from PySide6.QtWidgets import QApplication

from game_loop_studio.report_ui import report_html


class ReportRenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])   # the heading font lookup needs a running Qt app

    def test_bold_is_rendered(self):
        page = report_html("# 汇报\n## 需要处理\n**建议现在集中处理**：1 项，约 3 分钟。")
        self.assertIn("<b>建议现在集中处理</b>",page)
        self.assertNotIn("**",page)

    def test_text_is_still_escaped(self):
        page = report_html("## 本期统计\n**<script>** 与 a < b")
        self.assertIn("<b>&lt;script&gt;</b>",page)
        self.assertIn("a &lt; b",page)


if __name__ == "__main__":
    unittest.main()

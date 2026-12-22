import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import briefs,guide,packs,schema
from game_loop_studio.__main__ import build_parser

ROOT = Path(__file__).resolve().parents[1]


def commands():
    parser = build_parser()
    action = next(a for a in parser._actions if a.__class__.__name__=="_SubParsersAction")
    return set(action.choices)


class GuideContentTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid = packs.demo(self.db,self.home)

    def test_every_topic_renders_with_this_machines_facts(self):
        keys = [k for k,_,_ in guide.topics()]
        for key in ("start","prerequisites","briefs","human","workflow","contract","insights","cli","troubleshooting"):
            self.assertIn(key,keys)
        for key in keys:
            text = guide.render(key,self.db,self.home,self.pid)
            for token in ("<任务组编号>","<任务组名>","<项目名>","<流程 id>","<数据目录>"):
                self.assertNotIn(token,text,f"{key} 留有未填的 {token}")
        page = guide.render("briefs",self.db,self.home,self.pid)
        self.assertIn(str((self.home/"inbox"/"local_demo").resolve()),page)
        prompt = next(s for s in guide.snippets(page) if "不要执行任务本身" in s)
        self.assertIn(f"任务组 {self.pid}",prompt)
        self.assertIn("项目「本地演练」",prompt)
        self.assertIn(guide.command_prefix(self.home),prompt)

    def test_live_checks_report_workers_and_stage_coverage(self):
        text = guide.render("prerequisites",self.db,self.home,self.pid)
        self.assertIn("本机检查（实时）",text)
        self.assertIn("| 本地脚本 | script | 主力 | ✓",text)
        self.assertIn("每个执行阶段都有可用工人",text)
        self.db.execute("UPDATE workers SET role='DISABLED' WHERE backend='script'")
        self.assertIn("| 阶段工人覆盖 | ✗ |",guide.render("prerequisites",self.db,self.home,self.pid))

    def test_command_reference_is_generated_from_the_parser(self):
        text = guide.render("cli")
        for name in commands():
            self.assertIn(f"### {name}",text)
        self.assertIn("--source",text)

    def test_guide_pages_only_mention_real_commands(self):
        real = commands()
        for _,_,path in guide.topics():
            for name in re.findall(r"game-loop-studio(?:\.exe)? ([a-z][a-z0-9-]+)",path.read_text("utf-8")):
                self.assertIn(name,real,f"{path.name} 提到了不存在的命令 {name}")

    def test_one_vocabulary_everywhere(self):
        """Project > task group > work item: numbers always name the task group, never a 'project number'."""
        texts = [path.read_text("utf-8") for _,_,path in guide.topics()]
        texts += [(ROOT/"README.md").read_text("utf-8")]
        texts += [path.read_text("utf-8") for path in (ROOT/"src/game_loop_studio").glob("*.py")]
        for text in texts:
            self.assertNotIn("项目编号",text)
        concepts = guide.topic_path("concepts").read_text("utf-8")
        for term in ("项目","任务组","工作项","任务书","流程","阶段","工人","决定","集中处理","统计范围","追踪调查","经验"):
            self.assertIn(f"| {term}",concepts,f"术语表缺少 {term}")
        parser = build_parser()
        action = next(a for a in parser._actions if a.__class__.__name__=="_SubParsersAction")
        for name,sub in action.choices.items():
            for arg in sub._actions:
                if arg.dest=="project":
                    self.assertEqual(arg.metavar,"任务组编号",f"{name} 的编号参数应写明是任务组")
                if arg.option_strings==[] and arg.dest not in ("help",) and arg.help!="==SUPPRESS==":
                    self.assertTrue(arg.metavar or arg.help,f"{name} 的参数 {arg.dest} 缺少说明")
            self.assertTrue(dict((c.dest,c.help) for c in action._choices_actions).get(name),f"{name} 缺少命令说明")

    def test_readme_links_resolve(self):
        for link in re.findall(r"\]\(([^)#]+)\)",(ROOT/"README.md").read_text("utf-8")):
            if not link.startswith("http"):
                self.assertTrue((ROOT/link).is_file(),link)

    def test_inbox_readme_is_the_briefs_page(self):
        briefs.scan_inbox(self.db,self.home)
        self.assertEqual((self.home/"inbox"/"README.md").read_text("utf-8"),
                         (ROOT/"src/game_loop_studio/guide/04-briefs.md").read_text("utf-8"))

    def test_cli_guide_for_agents(self):
        run = lambda *a: subprocess.run([sys.executable,"-m","game_loop_studio","--data-dir",str(self.home),*a],
                                        capture_output=True,text=True,encoding="utf-8",timeout=60)
        listing = run("guide")
        self.assertEqual(listing.returncode,0,listing.stderr)
        self.assertIn("briefs",listing.stdout)
        page = run("guide","briefs","--project",str(self.pid))
        self.assertIn("local_demo",page.stdout)
        self.assertEqual(run("guide","nope").returncode,1)


class GuidePanelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_f1_context_copy_search_and_action(self):
        from PySide6.QtWidgets import QApplication
        from game_loop_studio.ui import Window
        with tempfile.TemporaryDirectory(dir=ROOT/".test-runs") as name:
            w = Window(Path(name))
            try:
                w.error = self.fail
                w.tabs.setCurrentIndex(1)
                w.help_shortcut.activated.emit()
                self.assertIs(w.tabs.currentWidget(),w.guide)
                self.assertEqual(w.guide.key,"human")
                w.guide.open("briefs")
                self.assertIn("任务书",w.guide.view.toPlainText())
                self.assertFalse(w.guide.action_button.isHidden())
                self.assertEqual(w.guide.action_button.text(),"打开任务书收件箱")
                index = next(i for i in range(w.guide.snippet.count()) if "不要执行任务本身" in w.guide.snippet.itemData(i))
                w.guide.snippet.setCurrentIndex(index)
                w.guide.copy_button.click()
                self.assertIn("不要执行任务本身",QApplication.clipboard().text())
                w.guide.search.setText("收件箱")
                visible = [w.guide.list.item(n).data(256) for n in range(w.guide.list.count()) if not w.guide.list.item(n).isHidden()]
                self.assertIn("briefs",visible)
                self.assertNotIn("templates",visible)
                w.import_guide()
                self.assertEqual(w.guide.key,"briefs")
            finally:
                w.close()


if __name__ == "__main__":
    unittest.main()

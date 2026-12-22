"""The three numbers of a batch: how often a person was asked (and how often that should not have been needed),
which problem classes keep coming back, and the quality of what was finished."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import faults,item_import,metrics,projects,reporting,scheduler,schema,store

ROOT = Path(__file__).resolve().parents[1]


class CauseTest(unittest.TestCase):
    def test_what_should_not_have_reached_a_person(self):
        cases = {
            ("EXEC_ERROR","CLI exited（可接手的工人都已尝试）"):"执行异常",
            ("STAGE_BLOCKED","两次尝试均在 PowerShell 启动前被运行策略拒绝。"):"运行环境",
            ("WORKER_QUESTION","交接数据将 TASK7-07 标为 DONE，但阶段结果为空，附件为 0。请提供定调文件。"):"上游没有交付文件",
            ("WORKER_QUESTION","输入包缺失：F:/Example Assets/demo_inputs/SAMPLE/ 目录不存在，请补充。"):"输入没有到位",
        }
        for (reason,question),label in cases.items():
            kind,text = metrics.decision_cause(reason,question)
            self.assertEqual(kind,"needless",question)
            self.assertIn(label,text)

    def test_real_judgements_stay_business(self):
        for reason,question in (("WORKER_QUESTION","请项目方确认权利主体全称与联系邮箱"),
                                ("STAGE_NEED_HUMAN","请在游戏里实机复核后签收"),
                                ("PRESTART_QUESTION","图标用哪个尺寸？")):
            self.assertEqual(metrics.decision_cause(reason,question)[0],"business",question)

    def test_defect_classes_are_stable_across_paths_and_numbers(self):
        a = metrics.defect_class("FAILED","Blender 在 E:/a/b.glb 退出码 3",{})
        b = metrics.defect_class("FAILED","Blender 在 F:/x/y.glb 退出码 7",{})
        self.assertEqual(a,b)
        self.assertEqual(metrics.defect_class("COMPLETED","x",{"environment_fault":"PowerShell 被拦截"})[0],"运行环境")
        self.assertEqual(metrics.defect_class("FAILED",faults.INTERNAL_PREFIX+"KeyError",{})[0],"工作台内部错误")
        self.assertEqual(metrics.defect_class("TIMEOUT","执行超过 1800 秒",{}),("超时",""))


class BatchTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid,_ = projects.create_group(self.db,self.home,"纸上花园","音频制作",("template","audio_production"))
        item_import.import_items(self.db,self.pid,[{"id":f"A{n}","title":f"音效 {n}","acceptance":["按工单交付"]} for n in (1,2,3)])
        with store.transaction(self.db):
            self.db.execute("""UPDATE workers SET role='PRIMARY',cooldown=0,tags='["produce","review"]' WHERE backend IN ('agy','codex')""")
        self.ids = [r[0] for r in self.db.execute("SELECT id FROM work_items WHERE project=? ORDER BY id",(self.pid,))]
        self.start = time.time()-1

    def run_stage(self, item, result, status="COMPLETED", backend="agy"):
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET cooldown=0")
        job = scheduler.claim(self.db,item_id=item,worker_backend=backend)
        self.assertIsNotNone(job)
        scheduler.finish(self.db,job,status,result,"")
        return job

    def test_interventions_defects_and_quality_of_a_batch(self):
        first,second,third = self.ids
        # A worker asks a real question, and one that the workbench should have handled.
        self.run_stage(first,{"verdict":"NEED_HUMAN","summary":"请确认授权主体全称","feedback":""})
        store.open_decision(self.db,second,"EXEC_ERROR","CLI exited（可接手的工人都已尝试）")
        # An environment fault on the third item, then a normal delivery.
        self.run_stage(third,{"summary":'{"error":"failed to start conversation: backend returned an empty conversation id"}'},"FAILED")
        with store.transaction(self.db):
            self.db.execute("UPDATE work_items SET status='DONE',stage='done',updated=? WHERE id=?",(time.time(),third))
        act = metrics.interventions(self.db,self.pid,self.start)
        self.assertEqual((act["business"],act["needless"]),(1,1))
        self.assertEqual(act["needless_causes"],{"执行异常":1})
        self.assertGreaterEqual(act["auto"],1)
        found = metrics.defects(self.db,self.pid,self.start)
        self.assertEqual([(g["category"],g["cause"],g["count"]) for g in found],[("运行环境","服务未能建立会话",1)])
        self.assertEqual(found[0]["group"],"音频制作")
        quality = metrics.quality(self.db,self.pid,self.start)
        self.assertEqual(quality["items"],1)
        self.assertEqual(quality["first_pass"],1.0)
        self.assertEqual(quality["returned"],0.0)

    def test_work_report_carries_the_numbers(self):
        self.run_stage(self.ids[0],{"verdict":"NEED_HUMAN","summary":"请确认授权主体全称","feedback":""})
        path = reporting.make_digest(self.db,self.home,self.pid)
        body = path.read_text("utf-8")
        self.assertIn("## 介入与质量",body)
        self.assertIn("真正需要你判断 1 次",body)

    def test_command_line(self):
        out = subprocess.run([sys.executable,"-m","game_loop_studio","--data-dir",str(self.home),"metrics","--json"],
                             capture_output=True,text=True,encoding="utf-8",timeout=120)
        self.assertEqual(out.returncode,0,out.stderr)
        data = json.loads(out.stdout)
        self.assertEqual(set(data),{"scope","interventions","defects","quality"})
        self.assertIn(str(self.pid),data["quality"])


class ExpertPagesTest(unittest.TestCase):
    def test_switch_hides_expert_pages_and_their_empty_section(self):
        from PySide6.QtWidgets import QApplication
        from game_loop_studio import nav,packs,ui
        app = QApplication.instance() or QApplication([])
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)/"studio"
        db = schema.init(home)
        packs.demo(db,home)
        db.close()
        window = ui.Window(home)
        self.addCleanup(window.close)
        shown = lambda: {b.label for b in window.nav.buttons.values() if not b.isHidden()}
        self.assertTrue(set(nav.EXPERT)<=shown())
        workers = next(i for i,b in window.nav.buttons.items() if b.label=="工人与额度")
        window.tabs.setCurrentIndex(workers)
        window.expert_on.setChecked(False)
        self.assertFalse(set(nav.EXPERT)&shown())
        self.assertIn("任务板",shown())
        self.assertNotEqual(window.tabs.currentIndex(),workers)
        resources = next(label for label,_ in window.nav.sections if label.text()=="资源")
        self.assertTrue(resources.isHidden())
        self.assertFalse(nav.expert_mode(window.db))
        window.expert_on.setChecked(True)
        self.assertTrue(set(nav.EXPERT)<=shown())


if __name__ == "__main__":
    unittest.main()

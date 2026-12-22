"""Defect reporting: what went wrong, by template, stage and class, without anything of the customer's in it."""
import json
import tempfile
import time
import unittest
from pathlib import Path

from game_loop_studio import diagnostics,projects,schema
from game_loop_studio.daemon import put

ROOT = Path(__file__).resolve().parents[1]
SECRET = "龙宫海港绝密项目"


class DiagnosticsTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid,_ = projects.create_from_template(self.db,self.home,"audio_production",SECRET)
        version = self.db.execute("SELECT max(id) FROM workflow_versions WHERE project=?",(self.pid,)).fetchone()[0]
        now = time.time()
        iid = self.db.execute("""INSERT INTO work_items(project,external_id,title,group_name,metadata,stage,status,
            priority,updated) VALUES(?,?,?,?,?,?,?,?,?)""",
            (self.pid,"BELL",SECRET+"的铜铃","默认","{}","asset_produce","QUEUED",100,now)).lastrowid
        for status,summary in (("LAUNCH_ERROR","启动失败：Codex 命令进程未启动"),
                               ("FAILED",f"{SECRET}的铜铃 E:\\客户\\原稿\\bell.wav 音色不对")):
            self.db.execute("""INSERT INTO stage_runs(item,version,stage,attempt,status,summary,started,finished)
                VALUES(?,?,'asset_produce',1,?,?,?,?)""",(iid,version,status,summary,now-10,now-5))

    def test_summary_names_the_template_and_class_but_nothing_of_the_customer(self):
        data = diagnostics.collect(self.db)
        text = json.dumps(data,ensure_ascii=False)
        self.assertNotIn(SECRET,text)
        self.assertNotIn("bell.wav",text)
        self.assertNotIn("客户",text)
        self.assertNotIn(str(self.home),text)
        classes = {(d["template"],d["stage"],d["category"]) for d in data["defects"]}
        self.assertIn(("audio_production","asset_produce","运行环境"),classes)
        system = next(d for d in data["defects"] if d["category"]=="运行环境")
        self.assertTrue(system["cause"])                   # a system fault keeps its cause: that is what gets fixed
        self.assertIn(("audio_production","asset_produce","执行失败"),classes)
        work = next(d for d in data["defects"] if d["category"]=="执行失败")
        self.assertEqual(work["cause"],"")                 # a work failure's words are the customer's content

    def test_sending_needs_consent_and_an_address(self):
        with self.assertRaisesRegex(ValueError,"同意"):
            diagnostics.send(self.db)
        put(self.db,diagnostics.CONSENT,1)
        with self.assertRaisesRegex(ValueError,"发送地址"):
            diagnostics.send(self.db)
        put(self.db,diagnostics.URL,"http://insecure.example")
        with self.assertRaisesRegex(ValueError,"https"):
            diagnostics.send(self.db)
        target = diagnostics.export(self.db,self.home/"diag.json")
        self.assertEqual(json.loads(target.read_text("utf-8"))["schema"],1)


if __name__ == "__main__":
    unittest.main()

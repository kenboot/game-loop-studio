import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import wave
import zlib
from pathlib import Path
from threading import Barrier,Event
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import briefs,item_control,item_import,packs,projects,schema,store
from game_loop_studio.scheduler import claim,finish

ROOT = Path(__file__).resolve().parents[1]


class Base(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)

    def brief(self,pid,raw,**kw):
        bid = briefs.create(self.db,pid,raw,**kw)
        row = briefs.load(self.db,bid)
        return bid,json.loads(row["plan"]),json.loads(row["issues"])


class BriefTest(Base):
    def test_planning_uses_named_sources_and_distinguishes_a_missing_original(self):
        supplier = self.home/"供方资料"
        supplier.mkdir()
        path = supplier/"SAMPLE-A_外包需求单.md"
        flow = {"workspaces":{"supplier":{"path":str(supplier)}}}
        raw = json.dumps([{"title":"村民动作","metadata":{"work_order":str(path)}}],ensure_ascii=False)
        bid,rows,_ = self.brief(self.pid,raw)
        brief = briefs.load(self.db,bid)
        source = briefs.create(self.db,self.pid,"原文要求三段动作",origin="file:"+path.name)
        briefs.discard(self.db,source)
        materials = briefs.planning_inputs(self.db,flow,rows,brief)
        for part in ("指定路径不存在",f"#{source} 原文","原文要求三段动作"):
            self.assertIn(part,materials)
        self.assertFalse(path.exists())
        briefs.create(self.db,self.pid,"相互冲突的版本",origin="file:"+path.name)
        self.assertIn("无法确定引用版本",briefs.planning_inputs(self.db,flow,rows,brief))
        path.write_text("现行文件内的验收尺寸","utf-8")
        materials = briefs.planning_inputs(self.db,flow,rows,brief)
        self.assertIn("现行文件内的验收尺寸",materials)
        self.assertNotIn("原文要求三段动作",materials)
        self.assertNotIn("现行文件内的验收尺寸",briefs.planning_inputs(self.db,{},rows,brief))

    def test_antigravity_planner_command_and_streamed_reply(self):
        # Replay an actual CLI-shaped response through process launch, parsing and saving the draft.
        request = "给港口灯塔制作两个动作\n"+"两段都需要独立播放。"*3000+"核对最后一帧"
        bid,_,_ = self.brief(self.pid,request)
        worker = self.db.execute("SELECT id FROM workers WHERE backend='agy'").fetchone()[0]
        self.db.execute("UPDATE workers SET role='PRIMARY' WHERE id=?",(worker,))
        fixture = self.home/"planner_cli.py"
        fixture.write_text("""import json,sys
from pathlib import Path
args = sys.argv
assert '-p' not in args and '--mode' not in args and '--dangerously-skip-permissions' not in args
assert args[args.index('--input-format')+1]==args[args.index('--output-format')+1]=='stream-json'
assert json.loads(args[args.index('--settings')+1])['toolPermission']=='strict'
event, = sys.stdin.buffer.read().decode('utf-8').splitlines()
turn = json.loads(event)
assert turn['event']=='user'
p = turn['message']['content']
assert len(p)>24000 and '核对最后一帧' in p and Path('prompt.md').read_text('utf-8')==p
assert '工作台核对的输入材料' in p and '给港口灯塔制作两个动作' in p
assert '本任务只需要读写文件' not in p and '只可写本阶段' not in p
doc = {'tasks':[{'id':'T01','title':'灯塔转动','instruction':'导出两个动作','acceptance':['两段可播放']}]}
result = {'verdict':'PASS','summary':'生成灯塔工单','feedback':'','attachments':[],'metrics':{},'notes_for_context':json.dumps(doc)}
print(json.dumps({'event':'init'}))
print(json.dumps({'event':'result','result':{'status':'SUCCESS','response':'','structured_output':result}}))
""","utf-8")
        with patch("game_loop_studio.runner.cli_command",return_value=[sys.executable,str(fixture)]):
            ok,message = briefs.plan_with_agent(self.home,bid,worker)
        self.assertTrue(ok,message)
        self.assertEqual(json.loads(briefs.load(self.db,bid)["plan"])[0]["id"],"T01")

    def test_legacy_antigravity_planner_retries_only_a_rejected_cli_option(self):
        bid,_,_=self.brief(self.pid,"给灯塔制作两个动作")
        worker=self.db.execute("SELECT id FROM workers WHERE backend='agy'").fetchone()[0]
        self.db.execute("UPDATE workers SET role='PRIMARY' WHERE id=?",(worker,))
        fixture=self.home/"legacy_cli.py"
        fixture.write_text("""import json,sys
from pathlib import Path
if '--input-format' in sys.argv:
    sys.stderr.write('flag provided but not defined: -input-format')
    sys.exit(2)
assert sys.argv[-2]=='-p' and '给灯塔制作两个动作' in sys.argv[-1]
assert json.loads(sys.argv[sys.argv.index('--settings')+1])['toolPermission']=='strict'
assert '--dangerously-skip-permissions' not in sys.argv
doc={'tasks':[{'id':'T01','title':'灯塔','instruction':'制作','acceptance':['可播放']}]}
result={'verdict':'PASS','summary':'已规划','notes_for_context':json.dumps(doc)}
print(json.dumps({'event':'result','result':{'structured_output':result}}))
""","utf-8")
        with patch("game_loop_studio.runner.cli_command",return_value=[sys.executable,str(fixture)]):
            ok,message=briefs.plan_with_agent(self.home,bid,worker)
        self.assertTrue(ok,message)
        self.assertEqual(self.db.execute("SELECT count(*) FROM executions WHERE worker=?",(worker,)).fetchone()[0],1)

    def test_planner_handles_nonzero_provider_results_and_releases_slot(self):
        bid,_,_ = self.brief(self.pid,"给灯塔制作两个动作")
        worker = self.db.execute("SELECT id FROM workers WHERE backend='agy'").fetchone()[0]
        self.db.execute("UPDATE workers SET role='PRIMARY' WHERE id=?",(worker,))
        original = briefs.load(self.db,bid)["raw"]
        fixture = self.home/"failed_cli.py"
        for error,denied,reason in (
                ("authentication failed or timed out",[],"超时"),
                ("failed to start conversation: backend returned an empty conversation id",[],"empty conversation id"),
                ("",[{"action":"read_file"}],"读取文件"),
                ("RESOURCE_EXHAUSTED: Individual quota reached. Resets in 2h",[],"冷却至")):
            with self.subTest(error=error,denied=denied):
                reply = {"event":"result","result":{"status":"ERROR","error":error,"denied_actions":denied}}
                fixture.write_text("import sys\nprint("+repr(json.dumps(reply))+")\nsys.exit(1)","utf-8")
                with patch("game_loop_studio.runner.cli_command",return_value=[sys.executable,str(fixture)]):
                    ok,message = briefs.plan_with_agent(self.home,bid,worker)
                self.assertFalse(ok)
                self.assertIn(reason,message)
                self.assertNotIn('"event"',message)
                row = briefs.load(self.db,bid)
                self.assertEqual((row["raw"],row["status"],row["planning_execution"]),(original,"DRAFT",None))
                current = next(w for w in briefs.planner_workers(self.db) if w["id"]==worker)
                self.assertEqual((current["busy"],current["auth_error"]),(0,0))
        self.assertGreater(current["cooldown"],time.time()+7100)
        with self.assertRaisesRegex(ValueError,"冷却至"):
            briefs.plan_with_agent(self.home,bid,worker)

    def setUp(self):
        super().setUp()
        self.pid = packs.demo(self.db,self.home)

    def test_aliases_pairs_and_repairs_are_reported(self):
        loose = [{"key":"A1","name":"甲","desc":"做甲","deps":"DEMO-01","prio":"20","color":"red"},
                 {"name":"乙","after":["A1","核对交付清单"]},{"description":"只有说明的任务，没有标题"}]
        _,rows,issues = self.brief(self.pid,"```json\n"+json.dumps(loose,ensure_ascii=False)+"\n```")
        self.assertEqual(rows[0],{"id":"A1","title":"甲","group":"","priority":20,
            "metadata":{"color":"red","instruction":"做甲"},"depends_on":[["DEMO-01","DONE"]]})
        self.assertEqual(rows[1]["depends_on"],[["A1","check"]])
        self.assertEqual(rows[2]["title"],"只有说明的任务，没有标题")
        self.assertFalse(briefs.has_errors(issues),issues)
        self.assertTrue(any("未识别字段" in i["message"] for i in issues))

    def test_workbench_fields_beside_a_task_move_into_metadata_quietly(self):
        planned = [{"id":"P1","title":"甲","instruction":"做甲","executor":"workbench","outputs":["a.wav"]}]
        _,rows,issues = self.brief(self.pid,json.dumps(planned,ensure_ascii=False))
        self.assertEqual((rows[0]["metadata"]["executor"],rows[0]["metadata"]["outputs"]),("workbench",["a.wav"]))
        self.assertFalse(any("未识别字段" in i["message"] for i in issues),issues)

    def test_planning_reads_each_task_declared_input_folder(self):
        # Example: input packages outside any workspace were not read, so the plan guessed at their contents.
        packages = self.home/"输入包"
        sheet = "# 需求单\n麻雀 .1 模型，.2 动作，回交一个 GLB"
        for name in ("A","B"):
            (packages/name/"reference").mkdir(parents=True)
            (packages/name/"需求单.md").write_text(sheet,"utf-8")
            (packages/name/"reference"/"gull.png").write_bytes(b"png")
        (packages/"A"/"规格.md").write_text("manifest 字段：brief_id,asset_id","utf-8")
        (packages/"B"/"check.py").write_text("print(1)","utf-8")
        tasks = [{"title":name,"metadata":{"input":str(packages/name),
                  "instruction":f"按 {(packages/name/'需求单.md').as_posix()} 制作"}} for name in ("A","B")]
        bid,rows,_ = self.brief(self.pid,json.dumps(tasks,ensure_ascii=False))
        materials = briefs.planning_inputs(self.db,{},rows,briefs.load(self.db,bid))
        self.assertNotIn("工作区外",materials)
        self.assertEqual(materials.count("麻雀 .1 模型"),1,materials)       # identical copies read once
        self.assertIn("内容与",materials)
        for part in ("manifest 字段：brief_id","reference/gull.png","check.py · 8 字节","本项声明的输入目录"):
            self.assertIn(part,materials)
        outside = self.home/"别处"/"说明.md"
        outside.parent.mkdir()
        outside.write_text("不该读到的内容","utf-8")
        rows[0]["metadata"]["instruction"] += f"，另见 {outside.as_posix()}"
        materials = briefs.planning_inputs(self.db,{},rows,briefs.load(self.db,bid))
        self.assertIn("位于任务组工作区外",materials)
        self.assertNotIn("不该读到的内容",materials)

    def test_markdown_decomposes_and_top_level_stays_parallel(self):
        md = "# 港口资源\n总体目标\n## 标志\n做标志\n## 路牌\n- 东码头\n- 西码头\n  - 西码头小牌\n"
        bid,rows,issues = self.brief(self.pid,md,filename="req.md")
        ids = {r["id"]:r for r in rows}
        self.assertEqual(briefs.load(self.db,bid)["title"],"港口资源")
        self.assertEqual(ids["T01"]["depends_on"],[])
        self.assertEqual(ids["T02-1"]["depends_on"],[])
        self.assertEqual(ids["T02-2-1"]["depends_on"],[["T02-1","DONE"]])
        self.assertEqual(ids["T02-1"]["group"],"路牌")

    def test_errors_block_confirmation_until_revised(self):
        bid,_,issues = self.brief(self.pid,json.dumps({"tasks":[{"id":"X","title":"x","depends_on":["Y"]},
                                                              {"id":"Y","title":"y","depends_on":["X"]},
                                                              {"id":"Z","title":"z","depends_on":["NOPE"]}]}))
        messages = " ".join(i["message"] for i in issues)
        self.assertIn("循环",messages)
        self.assertIn("NOPE",messages)
        with self.assertRaisesRegex(ValueError,"仍有错误"):
            briefs.confirm(self.db,bid)
        self.assertEqual(self.db.execute("SELECT count(*) FROM work_items WHERE external_id IN ('X','Y','Z')").fetchone()[0],0)
        briefs.revise(self.db,bid,json.dumps([{"id":"X","title":"x"},{"id":"Y","title":"y","depends_on":"X"}]))
        self.assertIn("新增 2 项",briefs.confirm(self.db,bid))
        self.assertEqual(briefs.load(self.db,bid)["status"],"CONFIRMED")
        with self.assertRaises(ValueError):
            briefs.confirm(self.db,bid)

    def test_container_metadata_and_dependencies_expand_to_leaves(self):
        doc = {"tasks":[{"id":"BASE","title":"基础"},
                        {"id":"SET","title":"一组","metadata":{"kind":"ui"},"parallel":True,"depends_on":["BASE"],
                         "subtasks":[{"id":"S1","title":"一"},{"id":"S2","title":"二"}]},
                        {"id":"AFTER","title":"收尾","depends_on":["SET"]}]}
        _,rows,issues = self.brief(self.pid,json.dumps(doc))
        ids = {r["id"]:r for r in rows}
        self.assertNotIn("SET",ids)
        self.assertEqual(ids["S2"]["metadata"]["kind"],"ui")
        self.assertEqual(ids["S2"]["depends_on"],[["BASE","DONE"]])
        self.assertEqual(sorted(ids["AFTER"]["depends_on"]),[["S1","DONE"],["S2","DONE"]])

    def test_inbox_files_become_drafts_and_are_never_auto_confirmed(self):
        briefs.scan_inbox(self.db,self.home)
        box = briefs.inbox_dir(self.home,"local_demo")
        (box/"from-agent.json").write_text(json.dumps({"source":"agent-x","tasks":[{"title":"外部任务"}]},ensure_ascii=False),"utf-8")
        old = time.time()-10
        os.utime(box/"from-agent.json",(old,old))
        created = briefs.scan_inbox(self.db,self.home)
        self.assertEqual(len(created),1)
        row = briefs.load(self.db,created[0])
        self.assertEqual((row["status"],row["source"],row["origin"]),("DRAFT","agent-x","inbox:from-agent.json"))
        self.assertFalse(list(box.glob("*.json")))
        self.assertEqual(len(list((box/"received").iterdir())),1)
        self.assertTrue((self.home/"inbox"/"README.md").is_file())
        self.assertEqual(self.db.execute("SELECT count(*) FROM work_items WHERE title='外部任务'").fetchone()[0],0)

    def test_one_bad_yaml_does_not_stop_the_inbox(self):
        box = briefs.inbox_dir(self.home,"local_demo")
        box.mkdir(parents=True)
        samples = {
            "a.yaml":"tasks: [{title: 无效日期, metadata: {due: 2026-13-01}}]",
            "b.yaml":"defaults: {metadata: invalid}\ntasks: [{title: 有效日期, metadata: {due: 2026-11-20}}]",
            "c.json":json.dumps([{"instruction":"  \n  "}]),
            "d.txt":"随后收到的需求",
        }
        for name,raw in samples.items():
            path = box/name
            path.write_text(raw,"utf-8")
            os.utime(path,(1,1))
        bids = briefs.scan_inbox(self.db,self.home)
        self.assertEqual(len(bids),4)
        invalid,valid,blank,last = [briefs.load(self.db,b) for b in bids]
        self.assertTrue(briefs.has_errors(json.loads(invalid["issues"])))
        self.assertTrue(briefs.has_errors(json.loads(blank["issues"])))
        self.assertIn("defaults.metadata",valid["issues"])
        self.assertEqual(json.loads(valid["plan"])[0]["metadata"]["due"],"2026-11-20")
        self.assertIn("新增 1 项",briefs.confirm(self.db,last["id"]))

    def test_inbox_retries_archiving_without_creating_a_second_draft(self):
        box = briefs.inbox_dir(self.home,"local_demo")
        box.mkdir(parents=True)
        (box/"received").write_text("暂时不能归档","utf-8")
        path = box/"新需求.txt"
        path.write_text("制作路牌","utf-8")
        os.utime(path,(1,1))
        self.assertEqual(len(briefs.scan_inbox(self.db,self.home)),1)
        self.assertEqual(briefs.scan_inbox(self.db,self.home),[])
        (box/"received").unlink()
        self.assertEqual(briefs.scan_inbox(self.db,self.home),[])
        self.assertEqual(len(list((box/"received").glob("*新需求.txt"))),1)
        self.assertEqual(len(briefs.pending(self.db,self.pid)),1)

    def test_agent_planning_revises_the_draft(self):
        bid,rows,issues = self.brief(self.pid,"帮我做一套港口的路牌，东西两个码头各一块")
        self.assertFalse(briefs.has_errors(issues))
        self.assertEqual(len(rows),1)
        self.assertIn("东西两个码头",rows[0]["metadata"]["instruction"])
        worker = self.db.execute("SELECT id FROM workers WHERE backend='codex'").fetchone()[0]
        with patch("game_loop_studio.runner.execute") as disabled:
            with self.assertRaisesRegex(ValueError,"停用"):
                briefs.plan_with_agent(self.home,bid,worker)
            disabled.assert_not_called()
        self.db.execute("UPDATE workers SET role='PRIMARY' WHERE id=?",(worker,))
        briefs.revise(self.db,bid,"改为南北两个码头，每块牌子附上验收照片")
        planned = {"title":"港口路牌","tasks":[{"id":"E","title":"东码头路牌","acceptance":["可读"]},
                                              {"id":"W","title":"西码头路牌","depends_on":["E"]}]}
        reply = {"verdict":"PASS","summary":"按码头拆分","notes_for_context":"```json\n"+json.dumps(planned,ensure_ascii=False)+"\n```"}
        with patch("game_loop_studio.runner.execute",return_value=("COMPLETED",reply,"log")) as run:
            ok,message = briefs.plan_with_agent(self.home,bid,worker)
        self.assertTrue(ok,message)
        prompt = (Path(run.call_args[0][1]["probe_dir"])/"plan.md").read_text("utf-8")
        self.assertIn("南北两个码头",prompt)
        self.assertNotIn("东西两个码头",prompt)
        self.assertIn("生成交付清单",prompt)
        row = briefs.load(self.db,bid)
        self.assertEqual([r["id"] for r in json.loads(row["plan"])],["E","W"])
        self.assertIn("按码头拆分",row["note"])
        with patch("game_loop_studio.runner.execute",return_value=("COMPLETED",
                {"verdict":"NEED_HUMAN","summary":"需求不清","feedback":"路牌尺寸是多少？"},"log")):
            ok,message = briefs.plan_with_agent(self.home,bid,worker)
        self.assertFalse(ok)
        self.assertIn("路牌尺寸",message)
        self.assertEqual(briefs.load(self.db,bid)["status"],"DRAFT")
        broken = {"verdict":"PASS","notes_for_context":'{"tasks":[]}'}
        with patch("game_loop_studio.runner.execute",return_value=("COMPLETED",broken,"log")):
            ok,message = briefs.plan_with_agent(self.home,bid,worker)
        self.assertFalse(ok)
        self.assertIn("没有可执行",message)
        self.assertEqual(briefs.load(self.db,bid)["plan"],row["plan"])
        clash = {"verdict":"PASS","notes_for_context":'[{"id":"DEMO-01","title":"新路牌"}]'}
        with patch("game_loop_studio.runner.execute",return_value=("COMPLETED",clash,"log")):
            ok,message = briefs.plan_with_agent(self.home,bid,worker)
        self.assertFalse(ok)
        self.assertIn("已占用",message)
        self.assertEqual(briefs.load(self.db,bid)["plan"],row["plan"])

    def test_generated_ids_reserved_across_concurrent_drafts_and_explicit_names(self):
        item_import.import_items(self.db,self.pid,[{"id":"T01","title":"保留"}])
        barrier = Barrier(2)
        def submit(text):
            with closing(store.connect(self.home)) as connection:
                barrier.wait(timeout=8)
                return briefs.create(connection,self.pid,text)
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(submit,"第一份需求\n第二行")
            b = pool.submit(submit,"另一份需求")
            first,second = a.result(),b.result()
        ids = [json.loads(briefs.load(self.db,b)["plan"])[0]["id"] for b in (first,second)]
        self.assertEqual(set(ids),{"T02","T03"})
        briefs.confirm(self.db,second)
        briefs.confirm(self.db,first)
        self.assertEqual(self.db.execute("SELECT title FROM work_items WHERE external_id='T01'").fetchone()[0],"保留")
        bid,rows,_ = self.brief(self.pid,json.dumps([{"title":"未编号"},{"id":"T04","title":"指名"}]))
        self.assertEqual([r["id"] for r in rows],["T05","T04"])
        item_import.import_items(self.db,self.pid,[{"id":"T05","title":"刚从别处入队"}])
        with self.assertRaisesRegex(ValueError,"预览已变化"):
            briefs.confirm(self.db,bid)
        self.assertIn("新增 2 项",briefs.confirm(self.db,bid))
        self.assertEqual(self.db.execute("SELECT title FROM work_items WHERE external_id='T05'").fetchone()[0],"刚从别处入队")

    def test_changed_explicit_update_requires_fresh_review(self):
        raw = json.dumps([{"id":"DEMO-01","title":"新名称"}])
        bid,_,_ = self.brief(self.pid,raw)
        self.db.execute("UPDATE work_items SET metadata='{\"revision\":2}' WHERE external_id='DEMO-01'")
        with self.assertRaisesRegex(ValueError,"预览已变化"):
            briefs.confirm(self.db,bid)
        base = json.loads(briefs.load(self.db,bid)["review_base"])
        self.assertEqual(base["DEMO-01"]["metadata"],{"revision":2})
        self.assertIn("更新 1 项",briefs.confirm(self.db,bid))

    def test_yaml_csv_edit_and_confirm_with_legacy_files_and_cli(self):
        for fmt,initial,updated in [
                ("yaml","tasks:\n  - title: 原稿\n    acceptance: [已验收]","tasks:\n  - title: 新稿\n    acceptance: [已验收]"),
                ("csv","title,instruction,priority\n原稿,交付图片,42","title,instruction,priority\n新稿,交付图片,42")]:
            with self.subTest(fmt=fmt):
                filename = "brief."+fmt
                bid,initial_rows,_ = self.brief(self.pid,initial,filename=filename,origin="cli")
                self.db.execute("UPDATE briefs SET source_format='',review_base=NULL,generated_ids='{}' WHERE id=?",(bid,))
                legacy = briefs.preview(self.db,bid)
                self.assertEqual(json.loads(legacy["plan"]),initial_rows)
                self.assertEqual(legacy["source_format"],fmt)
                rows,issues = briefs.revise(self.db,bid,updated)
                self.assertFalse(briefs.has_errors(issues),issues)
                self.assertEqual(rows[0]["title"],"新稿")
                self.assertEqual(rows[0]["id"],initial_rows[0]["id"])
                briefs.confirm(self.db,bid)
                actual = self.db.execute("SELECT metadata,priority FROM work_items WHERE external_id=?",(rows[0]["id"],)).fetchone()
                self.assertEqual((json.loads(actual["metadata"]),actual["priority"]),(rows[0]["metadata"],rows[0]["priority"]))

    def test_active_planner_is_exclusive_and_interrupted_draft_is_recovered(self):
        worker = self.db.execute("SELECT id FROM workers WHERE backend='codex'").fetchone()[0]
        self.db.execute("UPDATE workers SET role='PRIMARY' WHERE id=?",(worker,))
        bid,_,_ = self.brief(self.pid,"规划港口")
        second,_,_ = self.brief(self.pid,"规划灯塔")
        active,release = Event(),Event()
        def model(home,job):
            active.set()
            self.assertTrue(release.wait(8))
            return "COMPLETED",{"verdict":"NEED_HUMAN","feedback":"颜色？"},"log"
        with patch("game_loop_studio.runner.execute",side_effect=model), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(briefs.plan_with_agent,self.home,bid,worker)
            try:
                self.assertTrue(active.wait(8))
                with closing(schema.init(self.home)) as second_db:
                    self.assertEqual(briefs.load(second_db,bid)["status"],"PLANNING")
                    with self.assertRaisesRegex(ValueError,"已有规划"):
                        briefs.plan_with_agent(self.home,bid,worker)
                    with self.assertRaisesRegex(ValueError,f"任务书规划 #{bid}"):
                        briefs.plan_with_agent(self.home,second,worker)
                    with self.assertRaises(ValueError):
                        briefs.discard(second_db,bid)
            finally:
                release.set()
            self.assertFalse(future.result()[0])
        # Exit a separate planner process while its execution and file lock are live.
        child = """import os,sys
from unittest.mock import patch
from game_loop_studio.briefs import plan_with_agent
with patch('game_loop_studio.runner.execute',side_effect=lambda *_: os._exit(19)):
    plan_with_agent(sys.argv[1],int(sys.argv[2]),int(sys.argv[3]))
"""
        exited = subprocess.run([sys.executable,"-c",child,str(self.home),str(bid),str(worker)],
                                capture_output=True,timeout=30)
        self.assertEqual(exited.returncode,19,exited.stderr)
        self.assertEqual(briefs.load(self.db,bid)["status"],"PLANNING")
        with closing(schema.init(self.home)) as reopened:
            self.assertEqual(briefs.load(reopened,bid)["status"],"DRAFT")
            self.assertEqual(reopened.execute("SELECT state FROM executions ORDER BY id DESC LIMIT 1").fetchone()[0],"CANCELLED")
            self.assertIn("新增 1 项",briefs.confirm(reopened,bid))

    def test_cli_submit_and_confirm(self):
        path = Path(self.tmp.name)/"b.json"
        path.write_text(json.dumps([{"id":"CLI-1","title":"命令行任务"}],ensure_ascii=False),"utf-8")
        run = lambda *a: subprocess.run([sys.executable,"-m","game_loop_studio","--data-dir",str(self.home),*a],
                                        capture_output=True,text=True,encoding="utf-8",timeout=60)
        out = run("submit-brief",str(self.pid),str(path),"--source","agent")
        self.assertEqual(out.returncode,0,out.stderr)
        bid = int(out.stdout.split()[1])
        shown = json.loads(run("show-brief",str(bid),"--json").stdout)
        self.assertTrue(shown["confirmable"])
        self.assertEqual(run("confirm-brief",str(bid)).returncode,0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM work_items WHERE external_id='CLI-1'").fetchone()[0],1)


class TemplateTest(Base):
    def test_every_template_creates_a_project_with_a_valid_example(self):
        keys = {t["key"] for t in projects.templates()}
        self.assertTrue({"novel_writing","audio_production","ui_art_landing","interaction_polish","numeric_tuning"}<=keys)
        for key in keys:
            pid,examples = projects.create_from_template(self.db,self.home,key,key+" 测试")
            self.assertGreater(examples,0)
            draft = briefs.pending(self.db,pid)[0]
            self.assertFalse(briefs.has_errors(json.loads(draft["issues"])),(key,draft["issues"]))
            self.assertEqual(self.db.execute("SELECT paused FROM projects WHERE id=?",(pid,)).fetchone()[0],1)

    def test_novel_lanes_and_cross_item_handoff(self):
        pid,_ = projects.create_from_template(self.db,self.home,"novel_writing","长篇")
        briefs.confirm(self.db,briefs.pending(self.db,pid)[0]["id"])
        store.set_paused(self.db,pid,False)
        self.db.execute("UPDATE workers SET role='PRIMARY',tags='[\"produce\",\"review\"]',capacity=4 WHERE backend='codex'")
        world = claim(self.db,item_id=self.item(pid,"WORLD"))
        self.assertEqual(world["stage"]["id"],"foundation_draft")
        finish(self.db,world,"COMPLETED",{"verdict":"PASS","summary":"世界观草稿","attachments":["E:/w.md"]},"log")
        check = claim(self.db,item_id=self.item(pid,"WORLD"))
        self.assertEqual(check["stage"]["id"],"foundation_check")
        finish(self.db,check,"COMPLETED",{"verdict":"PASS","summary":"一致"},"log")
        claim(self.db,item_id=self.item(pid,"WORLD"))  # opens the human gate
        item_control.control(self.db,self.item(pid,"WORLD"),"approve")
        # This route skips the entire chapter lane. Sign-off must settle it even when dispatch is paused.
        self.assertEqual(self.status(pid,"WORLD"),"DONE")
        setting = claim(self.db,item_id=self.item(pid,"SETTING"))
        self.assertEqual(setting["item"]["upstream_items"]["WORLD"]["results"]["foundation_draft"]["attachments"],["E:/w.md"])
        for key in ("SETTING","TIMELINE","CAST"):
            self.db.execute("UPDATE work_items SET status='DONE',stage='done' WHERE id=?",(self.item(pid,key),))
        self.db.execute("DELETE FROM resource_locks")
        self.db.execute("UPDATE stage_runs SET status='CANCELLED' WHERE status='RUNNING'")
        chapter = claim(self.db,item_id=self.item(pid,"CH01"))
        self.assertEqual(chapter["stage"]["id"],"chapter_draft")
        self.assertEqual(chapter["item"]["metadata"]["pov"],"编目员")
        self.assertIn("WORLD",chapter["item"]["upstream_items"])

    def item(self,pid,key):
        return self.db.execute("SELECT id FROM work_items WHERE project=? AND external_id=?",(pid,key)).fetchone()[0]

    def status(self,pid,key):
        return self.db.execute("SELECT status FROM work_items WHERE project=? AND external_id=?",(pid,key)).fetchone()[0]


def run_script(pack, script, item):
    folder = Path(item["run_dir"])
    (folder/"input.json").write_text(json.dumps(item,ensure_ascii=False),"utf-8")
    subprocess.run([sys.executable,str(ROOT/"workflow_packs"/pack/"scripts"/script),"--input",str(folder/"input.json"),
                    "--result-out",str(folder/"result.json")],check=True,timeout=60)
    return json.loads((folder/"result.json").read_text("utf-8"))


class CheckScriptTest(Base):
    def item(self,**kw):
        folder = Path(self.tmp.name)/f"run{time.time_ns()}"
        folder.mkdir()
        return {"title":"t","run_dir":str(folder),"metadata":{},"previous_result":{},"stage_results":{},**kw}

    def test_manuscript_check(self):
        page = Path(self.tmp.name)/"chapter.md"
        page.write_text("第一章\n"+"潮水退去，她看见了沉船的桅杆。"*60+"“你看见了吗？\nTODO\n","utf-8")
        result = run_script("novel_writing","manuscript_check.py",self.item(previous_result={"attachments":[str(page)]}))
        self.assertEqual(result["verdict"],"REWORK")
        self.assertIn("占位符",result["feedback"])
        self.assertIn("不配对",result["feedback"])
        page.write_text("第一章\n"+"".join(f"第{i}段，潮声换了调子，她把记潮簿压在胸口。\n" for i in range(60))+"“你看见了吗？”\n","utf-8")
        result = run_script("novel_writing","manuscript_check.py",self.item(previous_result={"attachments":[str(page)]}))
        self.assertEqual(result["verdict"],"PASS",result)

    def test_audio_check(self):
        path = Path(self.tmp.name)/"ui_click.wav"
        with wave.open(str(path),"wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000)
            w.writeframes(b"".join(struct.pack("<h",int(30000*((i%40)/20-1))) for i in range(4800)))
        spec = {"sample_rate":48000,"channels":1,"max_sec":1,"peak_max_db":-3,"name_pattern":"ui_[a-z]+\\.wav"}
        result = run_script("audio_production","audio_check.py",
                            self.item(metadata={"audio":spec},previous_result={"attachments":[str(path)]}))
        self.assertEqual(result["verdict"],"REWORK")
        self.assertIn("峰值",result["feedback"])
        spec["peak_max_db"] = 0
        result = run_script("audio_production","audio_check.py",
                            self.item(metadata={"audio":spec},previous_result={"attachments":[str(path)]}))
        self.assertEqual(result["verdict"],"PASS",result)

    def test_png_check(self):
        def png(path,w,h,alpha):
            def chunk(kind,data):
                return struct.pack(">I",len(data))+kind+data+struct.pack(">I",zlib.crc32(kind+data))
            row = b"\x00"+b"\x00"*(w*(4 if alpha else 3))
            path.write_bytes(b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",w,h,8,6 if alpha else 2,0,0,0))
                             +chunk(b"IDAT",zlib.compress(row*h))+chunk(b"IEND",b""))
        spec = Path(self.tmp.name)/"ui_spec.json"
        spec.write_text(json.dumps({"assets":[{"name":"btn_ok_normal.png","width":20,"height":10,"alpha":True,"state_of":"btn_ok"},
                                              {"name":"btn_ok_pressed.png","width":20,"height":10,"alpha":True,"state_of":"btn_ok"}],
                                   "states":{"btn_ok":["normal","pressed"]}}),"utf-8")
        a,b = Path(self.tmp.name)/"btn_ok_normal.png",Path(self.tmp.name)/"btn_ok_pressed.png"
        png(a,20,10,True)
        png(b,20,12,False)
        result = run_script("ui_art_landing","png_check.py",self.item(previous_result={"attachments":[str(spec),str(a),str(b)]}))
        self.assertEqual(result["verdict"],"REWORK")
        self.assertIn("尺寸",result["feedback"])
        self.assertIn("透明",result["feedback"])
        png(b,20,10,True)
        result = run_script("ui_art_landing","png_check.py",self.item(previous_result={"attachments":[str(spec),str(a),str(b)]}))
        self.assertEqual(result["verdict"],"PASS",result)

    def test_simulate(self):
        curve = Path(self.tmp.name)/"curve.json"
        targets = Path(self.tmp.name)/"targets.json"
        levels = [{"level":n,"need":100*n,"rate":50} for n in range(1,11)]
        curve.write_text(json.dumps({"levels":levels}),"utf-8")
        targets.write_text(json.dumps({"max_step_ratio":1.35,"total_hours":[1,3],"bands":[{"from":1,"to":10,"minutes":[1,20]}]}),"utf-8")
        item = self.item(stage_results={"model_tables":{"attachments":[str(curve)]},"experience_target":{"attachments":[str(targets)]}})
        result = run_script("numeric_tuning","simulate.py",item)
        self.assertEqual(result["verdict"],"REWORK")
        self.assertIn("1→2",result["feedback"])
        levels = [{"level":n,"need":round(100*1.2**n),"rate":20} for n in range(1,11)]
        curve.write_text(json.dumps({"levels":levels}),"utf-8")
        result = run_script("numeric_tuning","simulate.py",item)
        self.assertEqual(result["verdict"],"PASS",result)

    def test_interaction_self_test(self):
        item = self.item(metadata={"project_dir":self.tmp.name,"test_command":f'"{sys.executable}" -c "print(\'3 passed\')"'})
        result = run_script("interaction_polish","run_tests.py",item)
        self.assertEqual(result["verdict"],"PASS",result)
        self.assertIn("3 passed",result["summary"])
        item["metadata"]["test_command"] = f'"{sys.executable}" -c "import sys; print(\'1 failed\'); sys.exit(1)"'
        self.assertEqual(run_script("interaction_polish","run_tests.py",item)["verdict"],"REWORK")
        self.assertEqual(run_script("interaction_polish","run_tests.py",self.item())["verdict"],"BLOCKED")


class BriefDialogTest(Base):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_dialog_blocks_errors_and_project_offers_draft(self):
        from game_loop_studio.brief_ui import BriefDialog
        from game_loop_studio.ui import Window
        w = Window(self.home)
        try:
            w.error = self.fail
            bid = briefs.create(w.db,w.pid,json.dumps([{"id":"Q","title":"q","depends_on":["MISSING"]}]))
            w.refresh_board()
            self.assertFalse(w.action_panel.isHidden())
            self.assertIn("任务书",w.action_choice.currentText())
            dialog = BriefDialog(w,bid)
            self.assertFalse(dialog.confirm_button.isEnabled())
            self.assertIn("MISSING",dialog.notes.toPlainText())
            with patch("game_loop_studio.brief_ui.text_editor",return_value=json.dumps([{"id":"Q","title":"q"}])):
                dialog.edit_button.click()
            self.assertTrue(dialog.confirm_button.isEnabled())
            dialog.confirm_button.click()
            self.assertIn("已确认",dialog.result_message)
            w.refresh_board()
            self.assertTrue(w.action_panel.isHidden())
        finally:
            w.close()

    def test_selected_task_shows_acceptance_and_real_replacement(self):
        from game_loop_studio.brief_ui import BriefDialog
        from game_loop_studio.ui import Window
        w = Window(self.home)
        try:
            item_import.import_items(w.db,w.pid,[{"id":"PRIOR","title":"初稿","group":"A","priority":10,
                "metadata":{"instruction":"原说明","acceptance":["原标准"],"owner":"制图组"},
                "depends_on":[["DEMO-02","DONE"]]}])
            raw = json.dumps([{"title":"新增","instruction":"导出港口图","acceptance":["透明背景"]},
                              {"id":"PRIOR","title":"修改","instruction":"新说明"}])
            bid = briefs.create(w.db,w.pid,raw)
            dialog = BriefDialog(w,bid)
            first = dialog.details.toPlainText()
            self.assertIn("透明背景",first)
            self.assertIn("导出港口图",first)
            self.assertFalse(dialog.plan_button.isEnabled())
            dialog.grid.selectRow(1)
            details = dialog.details.toPlainText()
            for token in ("原说明","新说明","原标准","（移除）","owner","制图组","DEMO-02","优先级","100"):
                self.assertIn(token,details)
            dialog.confirm()
            updated = w.db.execute("SELECT metadata,group_name,priority FROM work_items WHERE external_id='PRIOR'").fetchone()
            self.assertEqual((json.loads(updated["metadata"]),updated["group_name"],updated["priority"]),
                             ({"instruction":"新说明"},"",100))
        finally:
            w.close()


if __name__ == "__main__":
    unittest.main()

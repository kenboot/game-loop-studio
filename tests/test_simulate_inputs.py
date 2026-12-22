"""Keep flows from stalling: hold work whose inputs are not there yet (and start it by itself when they arrive),
simulate every task group without spending quota, and check that workers can really run commands."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import flows,inputs,item_import,probe,projects,scheduler,schema,simulate,store

ROOT = Path(__file__).resolve().parents[1]


class Base(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)


class InputsTest(Base):
    def test_mixed_language_directories_with_spaces_and_trailing_prose(self):
        root = self.root / "新用户 环境" / "素材 Folder"
        directory = (root / "输入包").as_posix() + "/"
        text = f"期望路径 {directory} 目录不存在，请先补充。"
        self.assertEqual(inputs.missing_in_text(text, {}), [directory])
        Path(directory).mkdir(parents=True)
        self.assertEqual(inputs.missing_in_text(text, {}), [])
        self.assertEqual(inputs.referenced({"instruction": f"已找到 {directory} 但清单待补。"}), [directory])
        self.assertEqual(inputs.referenced({"instruction": "按 F:/input/中的文件核对。"}), ["F:/input/"])
        self.assertEqual(inputs.referenced({"instruction": "请查 https://example.invalid/docs/。"}), [])
        self.assertEqual(inputs.referenced({"instruction": r"请读 “D:\美术 部门\资源(新)\角色 A” 后复核。"}),
                         ["D:/美术 部门/资源(新)/角色 A"])
        self.assertEqual(inputs.delivery_of({"instruction": f"输出到 `{directory}第一 批`。"}), directory + "第一 批")

    def test_chinese_filenames_in_instructions(self):
        order = "F:/Program Files/Example Assets/输入/SAMPLE-A_外包需求单.md"
        glb = "F:/Program Files/Example Assets/交付/角色.glb"
        self.assertEqual(inputs.referenced({"instruction":f"按 {order} 制作。起始文件 {glb}（含动作）。"}),[order,glb])

    def test_folder_then_words_then_file_names_the_file_in_that_folder(self):
        """TASK10-02 waited forever on 「SAMPLE 下已补齐的 SAMPLE-A_外包需求单.md」 read as one path."""
        package = self.root/"Program Files"/"SAMPLE"
        text = (f"读取 {package.as_posix()} 下已补齐的 SAMPLE-A_外包需求单.md 和 SAMPLE-A_开工材料核验.md。"
                f"在 {(self.root/'out.glb').as_posix()} 上新增动作。")
        meta = {"instruction":text}
        wanted = [(package/"SAMPLE-A_外包需求单.md").as_posix(),(package/"SAMPLE-A_开工材料核验.md").as_posix()]
        self.assertEqual(inputs.referenced(meta)[:2],wanted)
        package.mkdir(parents=True)
        for name in wanted:
            Path(name).write_text("ok","utf-8")
        (self.root/"out.glb").write_text("glb","utf-8")
        self.assertEqual(inputs.missing(meta),[])

    def test_list_of_input_paths_with_spaces_is_checked_separately(self):
        files = ["F:/Program Files/Example Assets/baseline.md","E:/Game Copy/proof.md"]
        self.assertEqual(inputs.referenced({"inputs":files}),files)

    def test_inputs_outputs_and_same_folder_references(self):
        package = (self.root/"pkg").as_posix()
        order = self.root/"docs"/"brief.md"
        meta = {"instruction":f"从 {package}/ 读取原稿。产物统一写入 {self.root.as_posix()}/out/A01。参考本单同目录的 refs/rain.png。",
                "work_order":str(order),"delivery":str(self.root/"deliver")}
        order.parent.mkdir()
        order.write_text("EFFECT-A","utf-8")
        found = inputs.referenced(meta)
        self.assertIn(package+"/",found)
        self.assertIn((order.parent/"refs/rain.png").as_posix(),found)
        self.assertFalse(any("out/A01" in p for p in found))          # written after 产物统一写入: an output
        self.assertEqual(len(inputs.missing(meta)),2)
        (self.root/"pkg").mkdir()
        self.assertEqual(inputs.missing(meta),[(order.parent/"refs/rain.png").as_posix()])

    def test_output_path_in_the_instruction_narrows_the_lock(self):
        """DESIGN-002 items named their folder only in the instruction and locked the whole supplier drive."""
        out = (self.root/"supplier"/"D2-B01").as_posix()
        meta = {"instruction":f"读取原稿后制作。产物统一写入 {out}。"}
        self.assertEqual(inputs.delivery_of(meta),out)
        self.assertEqual(inputs.delivery_of({**meta,"delivery":"X"}),"X")
        flow = {"workspaces":{"supplier":{"path":str(self.root/"supplier"),"access":"write"}}}
        scope = scheduler.write_scope({"metadata":meta},{"workdir":"supplier"},flow)
        self.assertEqual(scope,Path(out).resolve())

    def test_script_fields_a_pack_reads_without_default(self):
        script = self.root/"check.py"
        script.write_text('folder = item["metadata"]["delivery"]\nbudget = item["metadata"]["budget"]\n'
                          'name = item["metadata"].get("optional")\n',"utf-8")
        self.assertEqual(simulate.required_fields(script),{"delivery","budget"})

    def test_missing_input_holds_quietly_and_starts_when_it_arrives(self):
        pid,_ = projects.create_group(self.db,self.home,"纸上花园","道具")
        package = (self.root/"SAMPLE").as_posix()
        item_import.import_items(self.db,pid,[{"id":"H05","title":"浇水壶","acceptance":["按工单交付"],
                                         "metadata":{"instruction":f"从 {package}/ 读取输入包后制作。"}}])
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET role='PRIMARY' WHERE backend IN ('codex','agy')")
            self.db.execute("UPDATE projects SET paused=0 WHERE id=?",(pid,))
        self.assertIsNone(scheduler.claim(self.db))
        flow = flows.project_flow(self.db,pid)
        item = self.db.execute("SELECT * FROM work_items WHERE project=?",(pid,)).fetchone()
        reason = scheduler.project_queue(self.db,pid,flow,[item])[item["id"]][3]
        self.assertIn("等待输入",reason)
        self.assertEqual(self.db.execute("SELECT count(*) FROM decisions").fetchone()[0],0)
        from game_loop_studio.diagnosis import project_actions
        actions = project_actions(self.db,pid,{s["id"]:s for s in flow["stages"]},[item],
                                  scheduler.project_queue(self.db,pid,flow,[item]))
        self.assertTrue(any("等待输入" in a.title for a in actions))
        (self.root/"SAMPLE").mkdir()
        self.assertIsNotNone(scheduler.claim(self.db))


class SimulateTest(Base):
    def test_simulated_signoff_and_write_probe_leave_real_delivery_alone(self):
        pid = projects.create_project(self.db,self.home,"预演")
        delivery = self.root/"external"/"delivery"
        item_import.import_items(self.db,pid,[{"id":"A","title":"方向样件","acceptance":["方向符合需求"],
            "metadata":{"delivery":str(delivery),"outputs":[],"instruction":"项目方在 project-review/ 确认方向"}}])
        self.db.execute("""UPDATE workers SET role='PRIMARY',tags='["produce"]' WHERE backend='codex'""")
        report = simulate.simulate(self.home,[pid])
        self.assertEqual(report["groups"][pid]["done"],1)
        self.assertFalse(delivery.parent.exists())

    def test_every_group_runs_to_the_end_without_touching_real_data(self):
        pid,_ = projects.create_group(self.db,self.home,"纸上花园","音效",("template","audio_production"))
        item_import.import_items(self.db,pid,[{"id":f"S{n}","title":f"音效 {n}","acceptance":["按工单交付"]} for n in (1,2)])
        held,_ = projects.create_group(self.db,self.home,"纸上花园","等包",("template","audio_production"))
        item_import.import_items(self.db,held,[{"id":"W1","title":"等输入","acceptance":["按工单交付"],
                                          "metadata":{"instruction":f"从 {(self.root/'nowhere').as_posix()}/ 读取素材"}}])
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET role='PRIMARY' WHERE backend!='gemini'")
            self.db.execute("UPDATE workers SET cooldown=? WHERE backend='agy'",(time.time()+3600,))
        before = self.db.execute("SELECT count(*) FROM stage_runs").fetchone()[0]
        report = simulate.simulate(self.home)
        group = report["groups"][pid]
        self.assertEqual((group["done"],group["total"],group["blocked"]),(2,2,[]))
        self.assertEqual(group["human_stops"],2)                         # one listening sign-off per item
        self.assertIn("等待输入",report["groups"][held]["blocked"][0]["why"])
        self.assertTrue(any("Antigravity 冷却至" in n for n in report["environment"]))
        self.assertIn("全部走通",simulate.text(report))
        self.assertEqual(self.db.execute("SELECT count(*) FROM stage_runs").fetchone()[0],before)
        self.assertEqual(self.db.execute("SELECT count(*) FROM work_items WHERE status='DONE'").fetchone()[0],0)

    def test_builtin_basic_check_really_runs_on_the_handoff(self):
        from game_loop_studio import flow_design
        prompt = "读取 metadata.instruction 与 metadata.acceptance，把成品写进运行目录 run_dir，在 attachments 登记全部成品的绝对路径。"*2
        spec = {"name":"网络","stages":[
            {"id":"code","name":"改代码","kind":"agent","role":"produce","prompt":prompt},
            {"id":"code_check","name":"基础核验","kind":"check","rework":"code"},
            {"id":"code_review","name":"复核","kind":"agent","role":"review","prompt":prompt,"rework":"code"},
            {"id":"done","name":"已完成","kind":"terminal"}]}
        pid,_ = projects.create_group(self.db,self.home,"纸上花园","网络")
        result = flow_design.design(self.home,self.db,pid,"# 网络同步重构",[],lambda q:json.dumps(spec))
        projects.replace_flow(self.db,self.home,pid,("folder",result["folder"]))
        item_import.import_items(self.db,pid,[{"id":"N1","title":"帧同步","acceptance":["按工单交付"]}])
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET role='PRIMARY' WHERE backend!='gemini'")
        report = simulate.simulate(self.home,groups=[pid])
        self.assertEqual(report["groups"][pid]["done"],1)
        self.assertEqual(report["groups"][pid]["untested"],[])            # the built-in check ran for real


class ToolProbeTest(Base):
    def test_a_worker_that_answers_but_cannot_run_commands_fails(self):
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET role='PRIMARY' WHERE backend='codex'")
        codex = self.db.execute("SELECT id FROM workers WHERE backend='codex'").fetchone()[0]
        def works(home,job):
            marker = (job["probe_dir"]/"challenge.txt").read_text("utf-8")
            (job["probe_dir"]/probe.TOOL_FILE).write_text(marker,"utf-8")
            return "COMPLETED",{"verdict":"PASS","summary":marker},""
        def runs_shell(home,job):
            (job["probe_dir"]/"output.log").write_text('{"type":"item.completed","item":{"type":"command_execution","exit_code":0}}\n')
            return works(home,job)
        def refuses(home,job):
            return "COMPLETED",{"verdict":"BLOCKED","summary":"blocked by policy"},""
        with mock.patch.object(probe,"execute",runs_shell):
            self.assertEqual(probe.probe_worker(self.home,codex,tools=True)[0],"COMPLETED")
        with store.transaction(self.db):               # the mocked call never closed its execution record
            self.db.execute("UPDATE executions SET finished=?,state='COMPLETED'",(time.time(),))
        with mock.patch.object(probe,"execute",works):
            state,result,_ = probe.probe_worker(self.home,codex,tools=True)
            self.assertEqual(state,"FAILED")
            self.assertIn("没有成功执行命令的记录",result["summary"])
        self.db.execute("UPDATE executions SET finished=? WHERE finished IS NULL",(time.time(),))
        with mock.patch.object(probe,"execute",refuses):
            state,result,_ = probe.probe_worker(self.home,codex,tools=True)
        self.assertEqual(state,"FAILED")
        self.assertIn("没能用命令行写文件",result["summary"])


if __name__ == "__main__":
    unittest.main()

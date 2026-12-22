"""Boundary tests across this iteration's pieces, aimed at places where two rules could contradict each other:
a batch that promises no interruptions vs. a worker that asks; a batch compared only "as a whole" vs. items that
stop; criteria checked before the delivery boundary moves some of them out; the customer's own actions counted as
the product asking a person; anonymous diagnostics vs. flow names a studio chose itself."""
import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import briefs,customer,diagnostics,metrics,schema,studio
from game_loop_studio.store import open_decision
from tests.test_customer import task
from tests.test_work_order import wav

ROOT = Path(__file__).resolve().parents[1]


class EdgeCase(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.outside = Path(tmp.name)/"customer"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)

    def batch(self, *tasks, launch=True):
        pid,bid = customer.start(self.db,self.home,"audio_production","港口音效","港口场景音效")
        briefs.revise(self.db,bid,json.dumps({"title":"港口音效","tasks":list(tasks)},ensure_ascii=False))
        if launch:
            customer.launch(self.db,bid)
        return pid,bid

    def ids(self, pid):
        return [r[0] for r in self.db.execute("SELECT id FROM work_items WHERE project=? ORDER BY id",(pid,))]

    def open_decisions(self, iid):
        return self.db.execute("SELECT reason,question FROM decisions WHERE item=? AND resolved IS NULL",(iid,)).fetchall()


class NoInterruptionTest(EdgeCase):
    """A customer batch says it never stops to ask. A worker that asks is answered by the rule, not by a person."""

    def ask(self, iid):
        from game_loop_studio import scheduler
        self.db.execute("UPDATE workers SET role='PRIMARY',tags='[\"produce\",\"review\"]',capacity=4 WHERE backend='codex'")
        job = scheduler.claim(self.db,item_id=iid)
        self.assertIsNotNone(job)
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"NEED_HUMAN","summary":"铃声要几下？",
                                                   "feedback":"需求没写铃声敲几下","attachments":[]},"log")

    def test_a_worker_question_is_answered_by_convention_once_then_held(self):
        pid,_ = self.batch(task("BELL","铃"))
        iid = self.ids(pid)[0]
        self.ask(iid)
        self.assertEqual(self.open_decisions(iid),[])                      # no one is asked
        item = self.db.execute("SELECT status,stage,feedback FROM work_items WHERE id=?",(iid,)).fetchone()
        self.assertEqual((item["status"],item["stage"]),("QUEUED","sound_brief"))
        self.assertIn("惯例",item["feedback"])
        self.ask(iid)                                                      # asks again: it stops, and says why
        self.assertEqual(len(self.open_decisions(iid)),1)
        acts = metrics.interventions(self.db,pid)
        self.assertEqual(acts["business"]+acts["needless"],1)              # the answered one did not count as asking

    def test_expert_groups_still_ask(self):
        from game_loop_studio import projects,scheduler
        pid,_ = projects.create_from_template(self.db,self.home,"audio_production","专家组")
        bid = briefs.pending(self.db,pid)[0]["id"]
        briefs.revise(self.db,bid,json.dumps({"title":"x","tasks":[task("BELL","铃")]},ensure_ascii=False))
        briefs.confirm(self.db,bid)
        from game_loop_studio.store import set_paused
        set_paused(self.db,pid,False)
        iid = self.ids(pid)[0]
        self.ask(iid)
        self.assertEqual(len(self.open_decisions(iid)),1)


class HeldItemsTest(EdgeCase):
    def measure(self, pid, iid, rms):
        version = self.db.execute("SELECT max(id) FROM workflow_versions WHERE project=?",(pid,)).fetchone()[0]
        self.db.execute("""INSERT INTO stage_runs(item,version,stage,attempt,status,verdict,result,started,finished)
            VALUES(?,?,'audio_check',1,'COMPLETED','PASS',?,0,0)""",(iid,version,json.dumps({"metrics":{"rms_db":rms}})))
        self.db.execute("UPDATE work_items SET stage='mix_review',status='QUEUED' WHERE id=?",(iid,))

    def test_a_stopped_item_does_not_keep_the_rest_from_being_compared(self):
        from game_loop_studio import consistency
        pid,_ = self.batch(*(task(f"S{n}",f"声音{n}") for n in range(6)))
        ids = self.ids(pid)
        for iid,rms in zip(ids[:5],[-18.0,-18.4,-17.8,-18.1,-6.0]):
            self.measure(pid,iid,rms)
        open_decision(self.db,ids[5],"STAGE_BLOCKED","参考音频损坏","BLOCKED")    # never reaches the check
        self.assertEqual(consistency.check(self.db,pid),["S4"])

    def test_a_batch_where_nothing_finished_is_not_partly_done(self):
        pid,_ = self.batch(task("BELL","铃"),task("ROPE","绳"))
        for iid in self.ids(pid):
            open_decision(self.db,iid,"STAGE_BLOCKED","原稿损坏","BLOCKED")
        state = customer.batch_state(self.db,pid)
        self.assertNotEqual(state["text"],"部分完成")
        self.assertEqual(state["done"],0)


class FeedbackEdgesTest(EdgeCase):
    def test_only_finished_items_take_feedback(self):
        pid,_ = self.batch(task("BELL","铃"))
        iid = self.ids(pid)[0]
        with self.assertRaisesRegex(ValueError,"完成"):
            customer.feedback(self.db,iid,"尾音太长")                      # still in production
        self.db.execute("UPDATE work_items SET status='RUNNING' WHERE id=?",(iid,))
        with self.assertRaises(ValueError):
            customer.feedback(self.db,iid,"尾音太长")

    def test_a_studio_setting_named_like_the_comment_list_survives(self):
        studio.set_value(self.db,"feedback.channel","邮件")                  # the studio's own setting
        pid,_ = self.batch(task("BELL","铃"))
        iid = self.ids(pid)[0]
        self.db.execute("UPDATE work_items SET stage='done',status='DONE' WHERE id=?",(iid,))
        customer.feedback(self.db,iid,"尾音太长")
        data = studio.load(self.db)
        self.assertEqual(data["feedback"],{"channel":"邮件"})
        self.assertIn("尾音太长",studio.prompt_block(data))

    def test_a_comment_stays_with_its_kind_of_work(self):
        from game_loop_studio import scheduler
        pid,_ = self.batch(task("BELL","铃"))
        iid = self.ids(pid)[0]
        self.db.execute("UPDATE work_items SET stage='done',status='DONE' WHERE id=?",(iid,))
        customer.feedback(self.db,iid,"尾音太长")
        audio_later,_ = customer.start(self.db,self.home,"audio_production","下一批","港口场景音效")
        ui_batch,_ = customer.start(self.db,self.home,"ui_slicing","主菜单","主菜单切图")
        self.assertIn("尾音太长",studio.prompt_block(scheduler.studio_view(self.db,audio_later)))
        self.assertNotIn("尾音太长",studio.prompt_block(scheduler.studio_view(self.db,ui_batch)))
        legacy = {**studio.load(self.db),studio.COMMENTS:["所有交付都附中文说明"]}   # recorded without a template
        studio.save(self.db,legacy)
        self.assertIn("中文说明",studio.prompt_block(scheduler.studio_view(self.db,ui_batch)))

    def test_customer_comments_are_not_the_product_asking(self):
        pid,_ = self.batch(task("BELL","铃"))
        iid = self.ids(pid)[0]
        self.db.execute("UPDATE work_items SET stage='done',status='DONE' WHERE id=?",(iid,))
        customer.feedback(self.db,iid,"尾音太长")
        acts = metrics.interventions(self.db,pid)
        self.assertEqual(acts["business"]+acts["needless"],0)


class ResumeTest(EdgeCase):
    def test_a_held_item_goes_on_with_what_the_customer_adds(self):
        pid,_ = self.batch(task("BELL","铃"))
        iid = self.ids(pid)[0]
        with self.assertRaisesRegex(ValueError,"没有停下来"):
            customer.resume(self.db,iid,"按你的判断做")
        open_decision(self.db,iid,"STAGE_BLOCKED","参考音频损坏","BLOCKED")
        with self.assertRaisesRegex(ValueError,"补充说明"):
            customer.resume(self.db,iid,"   ")
        customer.resume(self.db,iid,"参考音频已换成新的")
        item = self.db.execute("SELECT status,stage,feedback FROM work_items WHERE id=?",(iid,)).fetchone()
        self.assertEqual((item["status"],item["stage"]),("QUEUED","sound_brief"))
        self.assertIn("参考音频已换成新的",item["feedback"])
        self.assertEqual(self.open_decisions(iid),[])
        self.assertEqual(customer.batch_state(self.db,pid)["text"],"制作中")

    def test_the_decisions_page_is_an_expert_page(self):
        from game_loop_studio import nav
        self.assertIn("需你决定",nav.EXPERT)
        self.assertNotIn("输入需求",nav.EXPERT)
        self.assertNotIn("结果与意见",nav.EXPERT)


class CriteriaAndBoundaryTest(EdgeCase):
    def test_coverage_is_judged_after_the_boundary_moves_criteria_out(self):
        # A files-only batch moves in-game criteria to "after delivery". If that was the only hand-written criterion,
        # the item no longer has one, and that must be said before start, not found by a reviewer later.
        pid,bid = self.batch({"id":"BELL","title":"铃","acceptance":["进游戏后在码头场景实机试听无爆音"],
                              "metadata":{"audio":{"channels":1,"min_sec":0.1,"max_sec":2}}},launch=False)
        errors = customer.questions(self.db,bid)["errors"]
        self.assertTrue(any("与需求一致" in m for _,m in errors),errors)

    def test_missing_input_is_reported_once(self):
        from unittest import mock
        from game_loop_studio.flows import project_flow
        pid,bid = self.batch(task("BELL","铃"),launch=False)
        flow = project_flow(self.db,pid)
        flow["inputs"] = [*flow["inputs"],{"id":"spec","label":"规格表","kinds":[".md"],"required":True}]
        with mock.patch.object(customer,"project_flow",return_value=flow), \
             mock.patch("game_loop_studio.briefs.project_flow",return_value=flow):
            briefs.refresh(self.db,bid)
            pending = customer.questions(self.db,bid)
        mentions = [m for m in pending["missing"]]+[m for _,m in pending["errors"] if "规格表" in m]
        self.assertEqual(len(mentions),1,pending)


class CriteriaFieldsTest(unittest.TestCase):
    FLOW = {"fields":[{"id":"audio.max_sec","type":"number","required":True},{"id":"audio.note","type":"text"}],
            "acceptance":[{"id":"spec","label":"规格","template":"最长 {audio.max_sec} 秒"},
                          {"id":"quality","label":"听感","template":"无削波"},
                          {"id":"intent","label":"与需求一致"},
                          {"id":"extra","label":"附注","template":"备注 {audio.note}"}]}

    def cover(self, acceptance, audio=None):
        from game_loop_studio import work_order
        return work_order.cover(self.FLOW,{"audio":audio if audio is not None else {"max_sec":2.0},"acceptance":acceptance})

    def test_numbers_always_come_from_the_fields(self):
        metadata,_ = self.cover(["【规格】最长 5 秒","清脆"])                # the planner wrote a different number
        specs = [c for c in metadata["acceptance"] if c.startswith("【规格】")]
        self.assertEqual(specs,["【规格】最长 2 秒"])

    def test_a_specific_hand_written_line_beats_a_plain_default(self):
        metadata,_ = self.cover(["【听感】尾音自然衰减，不被截断","清脆"])
        self.assertIn("【听感】尾音自然衰减，不被截断",metadata["acceptance"])
        self.assertNotIn("【听感】无削波",metadata["acceptance"])
        self.assertIn("【与需求一致】清脆",metadata["acceptance"])

    def test_optional_field_missing_falls_back_to_a_written_line_or_is_named(self):
        metadata,missing = self.cover(["清脆"])
        self.assertEqual([m[0] for m in missing],["extra"])
        metadata,missing = self.cover(["清脆","【附注】见设计单"])
        self.assertEqual(missing,[])

    def test_untagged_lines_survive_replacement(self):
        # Replacing a hand-written spec line shifts positions; the free-text line must still be found and tagged.
        metadata,missing = self.cover(["【规格】最长 9 秒","【规格】单声道","清脆"])
        self.assertEqual(missing[0][0],"extra")
        self.assertIn("【与需求一致】清脆",metadata["acceptance"])

    def test_text_criteria_and_nothing_at_all(self):
        metadata,missing = self.cover("清脆；短促")
        self.assertIn("【与需求一致】清脆",metadata["acceptance"])
        self.assertIn("短促",metadata["acceptance"])
        _,missing = self.cover([])
        self.assertIn("intent",[m[0] for m in missing])


class ArithmeticEdgesTest(unittest.TestCase):
    def test_outliers(self):
        from game_loop_studio.consistency import outliers
        self.assertEqual(outliers({1:1.0,2:50.0}),[])                       # too few to call anything an outlier
        self.assertEqual(outliers({1:-18.0,2:-18.0,3:-18.0,4:-18.0}),[])
        self.assertEqual([o[0] for o in outliers({1:-18.0,2:-18.0,3:-18.0,4:-10.0},gap=4.0)],[4])
        self.assertEqual(outliers({1:-18.0,2:-18.0,3:-18.0,4:-15.0},gap=4.0),[])
        self.assertEqual([o[0] for o in outliers({1:-30.0,2:-18.0,3:-18.2,4:-17.9,5:-18.1})],[1])

    def test_versions(self):
        from game_loop_studio import updates
        self.assertFalse(updates.newer("0.1.3","0.1.3.0"))
        self.assertFalse(updates.newer("garbage","0.1.3"))
        self.assertTrue(updates.newer("0.1.3.1","0.1.3"))


class ToolchainEdgesTest(unittest.TestCase):
    def test_no_build_for_this_computer_and_missing_archive(self):
        from unittest import mock
        from game_loop_studio import toolchain
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        with mock.patch.dict(os.environ,{"GLS_TOOLS_DIR":tmp.name}):
            with mock.patch.object(toolchain,"platform_key",return_value=None):
                with self.assertRaisesRegex(ValueError,"没有适用于这台电脑"):
                    toolchain.install("codex")
                self.assertIsNone(toolchain.installed("codex"))
                self.assertTrue(any("没有对应的官方版本" in line for line in toolchain.status()))
            with mock.patch.object(toolchain,"platform_key",return_value="win-x64"):
                with self.assertRaisesRegex(ValueError,"找不到安装包"):
                    toolchain.install("codex",Path(tmp.name)/"nope.tgz")
                marker = toolchain.folder("codex")/toolchain.MARKER
                marker.parent.mkdir(parents=True)
                marker.write_text(json.dumps({"version":"0.0.1","exe":"codex.exe"}),"utf-8")
                (marker.parent/"codex.exe").write_bytes(b"MZ")
                self.assertIsNone(toolchain.installed("codex"))              # an old version is not the pinned one


class StartEdgesTest(EdgeCase):
    def test_bad_start_leaves_nothing_behind(self):
        for title,requirement,needle in (("港口","  ","需求"),("  ","要铃声","名称")):
            with self.subTest(title=title), self.assertRaisesRegex(ValueError,needle):
                customer.start(self.db,self.home,"audio_production",title,requirement)
        self.assertEqual(self.db.execute("SELECT count(*) FROM briefs WHERE origin='customer'").fetchone()[0],0)
        self.assertFalse((self.home/"packs").exists() and any((self.home/"packs").iterdir()))

    def test_launching_twice_is_refused(self):
        pid,bid = self.batch(task("BELL","铃"))
        with self.assertRaises(ValueError):
            customer.launch(self.db,bid)
        self.assertEqual(len(self.ids(pid)),1)


class DiagnosticsEdgeTest(EdgeCase):
    def test_a_studio_named_flow_is_not_reported_by_name(self):
        self.assertEqual(diagnostics.template_of("audio_production_1a2b3c4d"),"audio_production")
        self.assertEqual(diagnostics.template_of("纸上花园_EFFECT-A"),"自定义流程")
        self.assertEqual(diagnostics.template_of("custom_flow"),"自定义流程")


if __name__ == "__main__":
    unittest.main()

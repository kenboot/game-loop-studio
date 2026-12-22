from routing_fixture import routing_group
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock,patch

from game_loop_studio import flows,item_import,kimi,schema
from game_loop_studio.probe import probe_worker
from game_loop_studio.quotas import kimi_quota_text
from game_loop_studio.scheduler import claim,finish


class KimiTest(unittest.TestCase):
    def setUp(self):
        root=Path(__file__).resolve().parents[1]/".test-runs"
        root.mkdir(exist_ok=True)
        self.tmp=tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name)
        self.folder=self.base/"job"
        self.folder.mkdir()
        self.key="session_00000000-0000-0000-0000-000000000001"
        self.entry={"sessionId":self.key,"workDir":str(self.folder),"sessionDir":str(self.base/"sessions"/self.key)}
        self.env=patch.dict(os.environ,{"KIMI_CODE_HOME":str(self.base)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.result=dict(verdict="PASS",summary="完成",feedback="",notes_for_context="",metrics={},attachments=[])

    def adapter(self,attempts,index):
        (self.base/"session_index.jsonl").write_text("\n".join(json.dumps(e) for e in index),"utf-8")
        seen=[]
        def start(args,**kw):
            self.assertEqual(kw["cwd"],self.folder)
            self.assertNotIn("--continue",args)
            seen.append(args)
            events=attempts[len(seen)-1]
            process=Mock(returncode=0)
            process.poll.return_value=0 if events is not None else None
            for event in events or []:
                kw["stdout"].write((json.dumps(event)+"\n").encode())
            return process
        with patch("game_loop_studio.kimi.subprocess.Popen",side_effect=start),patch("game_loop_studio.runner.stop_tree"):
            status,result,_=kimi.run(["kimi","--output-format","stream-json","工单"],self.folder,None,{},time.monotonic()-1,Mock())
        self.assertEqual(status,"COMPLETED")
        return result,seen

    def test_timeout_resumes_exact_session_then_repairs_bad_receipt(self):
        bad={**self.result,"notes_for_context":[]}
        attempts=[None,[{"role":"assistant","content":json.dumps(bad)}],
                  [{"role":"assistant","content":[{"type":"text","text":json.dumps(self.result)}]}]]
        result,args=self.adapter(attempts,[{**self.entry,"workDir":str(self.base)},self.entry])
        self.assertEqual(result,self.result)
        self.assertNotIn("-S",args[0])
        self.assertTrue(all(a[a.index("-S")+1]==self.key for a in args[1:]))
        self.assertEqual(len(list(self.folder.glob("kimi-turn*"))),3)

    def test_ambiguous_session_and_tool_only_receipt_hold_for_review(self):
        other={**self.entry,"sessionId":self.key[:-1]+"2"}
        result,args=self.adapter([None],[self.entry,other])
        self.assertEqual((result["verdict"],len(args)),("BLOCKED",1))
        output=self.folder/"output.log"
        output.write_text("\n".join(json.dumps(e) for e in [
            {"role":"assistant","content":json.dumps(self.result)},
            {"role":"assistant","tool_calls":[{}]},{"role":"tool","content":json.dumps(self.result)}]),"utf-8")
        with self.assertRaises(ValueError):
            kimi.receipt(output,self.folder,None)

    def test_retry_keeps_original_session_and_charges_only_new_usage(self):
        old=self.base/"54"
        old.mkdir()
        (self.base/"session_index.jsonl").write_text(json.dumps({**self.entry,"workDir":str(old)}),"utf-8")
        (old/"kimi-session.json").write_text(json.dumps({"id":self.key}),"utf-8")
        context={"id":25,"stage":"draft_make","metadata":{"delivery":str(self.base)}}
        for path in (old,self.folder):
            (path/"input.json").write_text(json.dumps(context),"utf-8")
        def start(args,**kw):
            self.assertEqual(kw["cwd"],old)
            self.assertEqual(args[args.index("-S")+1],self.key)
            kw["stdout"].write(json.dumps({"role":"assistant","content":json.dumps(self.result)}).encode())
            child=Mock(returncode=0)
            child.poll.return_value=0
            return child
        with patch("game_loop_studio.kimi.subprocess.Popen",side_effect=start),patch.object(kimi,"native_usage",
                side_effect=[({"total_tokens":100},"max"),({"total_tokens":137},"max")]):
            status,result,_=kimi.run(["kimi","工单"],self.folder,None,{},time.monotonic()+30,Mock(),resume_from=old)
            self.assertEqual((status,result),("COMPLETED",self.result))
            self.assertEqual(kimi.session_usage(self.folder),({"total_tokens":37},"max"))
        context["id"]=26
        (self.folder/"input.json").write_text(json.dumps(context),"utf-8")
        with patch("game_loop_studio.kimi.subprocess.Popen") as proc:
            _,result,_=kimi.run(["kimi","工单"],self.folder,None,{},time.monotonic()+30,Mock(),resume_from=old)
            self.assertEqual(result["verdict"],"BLOCKED")
            proc.assert_not_called()

    def test_independent_routes_capacity_and_throttling(self):
        db=schema.init(self.base)
        self.addCleanup(db.close)
        pid,_ = routing_group(db)
        db.execute("update workers set role='PRIMARY' where backend!='script'")
        item_import.import_items(db,pid,[{"id":key,"title":key,"acceptance":["按工单交付"]} for key in ("a","b","c","d")])
        def eligible(idx,backend):
            return claim(db,item_id=idx,worker_backend=backend)
        first=eligible(1,"kimi")
        self.assertIsNotNone(first)
        self.assertIsNone(eligible(2,"kimi"))
        with self.assertRaisesRegex(ValueError,"并发已满"):
            probe_worker(self.base,first["worker"]["id"])
        finish(db,first,"RATE_LIMITED",{"summary":"429"},"log")
        self.assertEqual(db.execute("select cooldown from workers where backend='agy'").fetchone()[0],0)
        db.execute("update workers set cooldown=0")
        db.execute("update work_items set stage='final_make' where id in (2,3)")
        db.execute("update work_items set metadata=? where id=3",(json.dumps({"ruling":"定稿返修","acceptance":["按工单交付"]}),))
        self.assertIsNone(eligible(2,"kimi"))
        tex=eligible(3,"kimi")
        self.assertIsNotNone(tex)
        finish(db,tex,"COMPLETED",{"verdict":"PASS","summary":"ok"},"log")
        db.execute("update work_items set stage='draft_review' where id=4")
        db.execute("update work_items set pinned=(select id from workers where backend='agy') where id=4")
        self.assertIsNone(eligible(4,"kimi"))
        first=claim(db,item_id=4)
        self.assertEqual(first["worker"]["backend"],"codex")
        finish(db,first,"RATE_LIMITED",{"summary":"usage_limit_reached"},"log")
        fallback=claim(db,item_id=4)
        self.assertEqual(fallback["worker"]["backend"],"agy")
        note=db.execute("select assignment from stage_runs where id=?",(fallback["run"],)).fetchone()[0]
        self.assertIn("备选接手",note)
        self.assertIn("冷却至",note)
        finish(db,fallback,"RATE_LIMITED",{"summary":"429 Too Many Requests"},"log")
        self.assertIsNone(claim(db,item_id=4))
        self.assertEqual(tuple(db.execute("select stage,status from work_items where id=4").fetchone()),("draft_review","QUEUED"))
        self.assertEqual(db.execute("select count(*) from decisions where item=4").fetchone()[0],0)

    def test_production_receipt_requires_this_runs_changed_model(self):
        delivery=self.base/"delivery"
        model=delivery/"exports"/"asset.glb"
        model.parent.mkdir(parents=True)
        model.write_bytes(b"original")
        baseline={model:kimi.file_hash(model)}
        self.result["attachments"]=[str(model)]
        log=self.folder/"output.log"
        log.write_text(json.dumps({"role":"assistant","content":json.dumps(self.result)}),"utf-8")
        with self.assertRaisesRegex(ValueError,"与领单时相同"):
            kimi.receipt(log,self.folder,delivery,baseline)
        model.write_bytes(b"revision")
        self.assertEqual(kimi.receipt(log,self.folder,delivery,baseline),self.result)

    def test_native_usage_and_quota(self):
        (self.base/"session_index.jsonl").write_text(json.dumps(self.entry),"utf-8")
        wire=Path(self.entry["sessionDir"])/"agents/main/wire.jsonl"
        wire.parent.mkdir(parents=True)
        record={"type":"usage.record","usageScope":"turn","usage":{"inputOther":10,"output":2,"inputCacheRead":8,"inputCacheCreation":1}}
        wire.write_text("\n".join(json.dumps(r) for r in [record,{**record,"type":"trace"},record,
            {"type":"llm.request","kind":"loop","modelAlias":"kimi/test","thinkingEffort":"max"}]),"utf-8")
        usage,effort=kimi.session_usage(self.folder)
        self.assertEqual((usage["total_tokens"],usage["cached_tokens"],effort),(42,16,"max"))
        result={"data":{"kind":"ok","quota":{"usages":{"limit5h":{"usedRatio":0.18},"limit7d":{"usedRatio":0.02}}}}}
        self.assertIn("5 小时剩余 82.00%",kimi_quota_text(result))
        self.assertIn("7 天剩余 98.00%",kimi_quota_text(result))

    def test_equal_priority_makers_share_the_queue(self):
        db=schema.init(self.base)
        self.addCleanup(db.close)
        pid,_ = routing_group(db)
        db.execute("update workers set role='PRIMARY' where backend in ('agy','kimi')")
        item_import.import_items(db,pid,[{"id":key,"title":key,"acceptance":["按工单交付"]} for key in ("a","b")])
        first=claim(db,item_id=1)
        self.assertIsNone(claim(db,item_id=2))
        finish(db,first,"COMPLETED",{"verdict":"PASS","summary":"ok"},"log")
        second=claim(db,item_id=2)
        self.assertEqual({first["worker"]["backend"],second["worker"]["backend"]},{"agy","kimi"})

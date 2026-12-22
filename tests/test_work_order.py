"""Typed work orders and the managed project library: a template states what it needs and what it delivers, a brief
is checked against that before it can start, the files live in the workbench's own library, and finished work is
exported in one step."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import briefs,delivery_gate,flows,library,projects,scheduler,schema,store,studio,work_order
from game_loop_studio.runner import handoff_brief
from game_loop_studio.workflow import stages,validate

ROOT = Path(__file__).resolve().parents[1]
FLOW = {"fields":[{"id":"audio.channels","label":"声道","type":"choice","choices":[1,2],"required":True},
                  {"id":"audio.sample_rate","label":"采样率","type":"integer","profile":"audio.sample_rate","default":48000},
                  {"id":"audio.max_sec","label":"最长","type":"number","required":True},
                  {"id":"audio.loop","label":"循环","type":"boolean","default":False},
                  {"id":"tags","label":"标签","type":"list"}]}


def wav(path, seconds=0.2, channels=1):
    path.parent.mkdir(parents=True,exist_ok=True)
    with wave.open(str(path),"wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(2)
        out.setframerate(48000)
        out.writeframes(b"\x10\x00"*int(48000*seconds)*channels)
    return path


class FieldsTest(unittest.TestCase):
    def test_item_then_profile_then_default(self):
        metadata,problems = work_order.resolve(FLOW,{"audio":{"channels":"2","max_sec":"3.5","loop":"是"},"tags":"木质、轻"},
                                               {"audio":{"sample_rate":44100}})
        self.assertEqual(problems,[])
        self.assertEqual(metadata["audio"],{"channels":2,"max_sec":3.5,"loop":True,"sample_rate":44100})
        self.assertEqual(metadata["tags"],["木质","轻"])
        self.assertEqual(work_order.resolve(FLOW,{"audio":{"channels":1,"max_sec":1}})[0]["audio"]["sample_rate"],48000)

    def test_missing_and_wrong_values_are_named(self):
        original = {"audio":{"channels":3}}
        _,problems = work_order.resolve(FLOW,original)
        messages = " ".join(p[2] for p in problems)
        self.assertIn("声道",messages)
        self.assertIn("可选值",messages)
        self.assertIn("metadata.audio.max_sec",messages)
        self.assertEqual(original,{"audio":{"channels":3}})           # the caller's dict is never edited

    def test_malformed_declarations_are_rejected(self):
        for bad,needle in (({"inputs":[{"id":"Bad Slot"}]},"inputs"),
                           ({"inputs":[{"id":"ref","kinds":["wav"]}]},"kinds"),
                           ({"fields":[{"id":"a","type":"date"}]},"type"),
                           ({"fields":[{"id":"a","type":"choice"}]},"choices"),
                           ({"fields":[{"id":"a","type":"integer","default":"x"}]},"默认值"),
                           ({"deliverables":[{"id":"out","pattern":"../x.wav"}]},"pattern")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError,needle):
                work_order.validate_sections(bad)
        source = (ROOT/"workflow_packs"/"audio_production"/"workflow.yaml").read_text("utf-8")
        flow = validate(source,ROOT/"workflow_packs"/"audio_production")
        self.assertTrue(work_order.typed(flow))
        with self.assertRaisesRegex(ValueError,"pattern"):
            validate(source.replace('pattern: "*.wav"','pattern: "C:/x/*.wav"'),ROOT/"workflow_packs"/"audio_production")


class LibraryCase(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.outside = Path(tmp.name)/"customer"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid,_ = projects.create_from_template(self.db,self.home,"audio_production","港口音效")
        for draft in briefs.pending(self.db,self.pid):
            briefs.discard(self.db,draft["id"])
        self.refs = [wav(self.outside/"refs"/"bell.wav"),wav(self.outside/"refs"/"rope.wav")]

    def brief(self, *tasks):
        return briefs.create(self.db,self.pid,json.dumps({"title":"港口","tasks":list(tasks)},ensure_ascii=False))

    def errors(self, bid):
        return [i for i in json.loads(briefs.load(self.db,bid)["issues"]) if i["level"]=="error"]


class TypedBriefTest(LibraryCase):
    def test_missing_field_blocks_confirmation_and_profile_fills_the_rest(self):
        studio.set_value(self.db,"audio.name_pattern","sfx_[a-z_]+\\.wav")
        bid = self.brief({"id":"BELL","title":"铃","acceptance":["清脆"],"metadata":{"audio":{"min_sec":0.5,"max_sec":2}}})
        self.assertEqual([(e["task"],"声道" in e["message"]) for e in self.errors(bid)],[("BELL",True)])
        with self.assertRaisesRegex(ValueError,"声道"):
            briefs.confirm(self.db,bid)
        briefs.revise(self.db,bid,json.dumps({"title":"港口","tasks":[{"id":"BELL","title":"铃","acceptance":["清脆"],
            "metadata":{"audio":{"channels":2,"min_sec":0.5,"max_sec":2}}}]},ensure_ascii=False))
        self.assertEqual(self.errors(bid),[])
        briefs.confirm(self.db,bid)
        meta = json.loads(self.db.execute("SELECT metadata FROM work_items WHERE external_id='BELL'").fetchone()[0])
        self.assertEqual(meta["audio"]["name_pattern"],"sfx_[a-z_]+\\.wav")
        self.assertEqual(meta["audio"]["sample_rate"],48000)

    def test_files_are_copied_into_the_library_and_bound_to_every_task(self):
        bid = self.brief({"id":"BELL","title":"铃","acceptance":["清脆"],"metadata":{"audio":{"channels":1,"min_sec":0.1,"max_sec":2}}},
                         {"id":"ROPE","title":"绳","acceptance":["麻绳"],"metadata":{"audio":{"channels":1,"min_sec":0.1,"max_sec":2}}})
        added = library.attach(self.db,bid,"reference",[self.outside/"refs"])
        self.assertEqual(len(added),2)
        self.assertTrue(all(library.managed(self.home,p) for p in added))
        with self.assertRaisesRegex(ValueError,"只接受"):
            library.attach(self.db,bid,"reference",[self.outside/"refs"/"bell.wav",self.write("notes.txt")])
        with self.assertRaisesRegex(ValueError,"没有输入槽位"):
            library.attach(self.db,bid,"textures",[self.refs[0]])
        for ref in self.refs:
            ref.unlink()                                   # the customer's originals may disappear; copies stay
        briefs.confirm(self.db,bid)
        for key in ("BELL","ROPE"):
            item = self.db.execute("SELECT * FROM work_items WHERE external_id=?",(key,)).fetchone()
            meta = json.loads(item["metadata"])
            self.assertEqual(sorted(Path(p).name for p in meta["inputs"]),["bell.wav","rope.wav"])
            self.assertTrue(all(Path(p).is_file() for p in meta["inputs"]))
            self.assertTrue(library.managed(self.home,meta["delivery"]))
            self.assertTrue(Path(meta["delivery"]).is_dir())
            self.assertEqual(meta["outputs"],["*.wav"])
            self.assertIn("参考音频",handoff_brief({"metadata":meta,"stage_name":"素材制作"}))
        job = scheduler.claim(self.db,item_id=item["id"])
        if job is not None:                               # ready to dispatch once a capable worker exists
            self.assertEqual(job["item"]["external_id"],"ROPE")

    def write(self, name, text="x"):
        path = self.outside/name
        path.write_text(text,"utf-8")
        return path

    def test_required_slot_and_single_file_slot(self):
        flow = {"inputs":[{"id":"spec","label":"规格表","kinds":[".md"],"required":True}]}
        bid = self.brief({"id":"BELL","title":"铃","acceptance":["清脆"],"metadata":{"audio":{"channels":1,"min_sec":0.1,"max_sec":2}}})
        self.assertTrue(any("规格表" in m for m in library.slot_problems(self.db,flow,bid)))
        self.assertEqual(library.slot_problems(self.db,{"inputs":[]},bid),[])
        first = library.attach(self.db,bid,"reference",[self.refs[0]])
        self.assertEqual(len(library.by_slot(self.db,bid)["reference"]),1)
        library.detach(self.db,library.brief_inputs(self.db,bid)[0]["id"])
        self.assertFalse(Path(first[0]).exists())
        self.assertEqual(library.by_slot(self.db,bid),{})

    def test_item_is_only_delivered_with_its_files(self):
        bid = self.brief({"id":"BELL","title":"铃","acceptance":["清脆"],"metadata":{"audio":{"channels":1,"min_sec":0.1,"max_sec":2}}})
        briefs.confirm(self.db,bid)
        item = self.db.execute("SELECT * FROM work_items WHERE external_id='BELL'").fetchone()
        flow = flows.project_flow(self.db,self.pid)
        meta = json.loads(item["metadata"])
        self.assertIn("*.wav",delivery_gate.before_gate(flow,stages(flow)["done"],meta))
        wav(Path(meta["delivery"])/"sfx_bell.wav")
        self.assertEqual(delivery_gate.before_gate(flow,stages(flow)["done"],meta),"")


CLASSES = {"fields":FLOW["fields"],
           "acceptance":[{"id":"spec","label":"规格","template":"{audio.channels} 声道，最长 {audio.max_sec} 秒，循环：{audio.loop}"},
                         {"id":"intent","label":"与需求一致","hint":"音色与需求一致"}]}


class CriteriaCoverTest(unittest.TestCase):
    def test_checkable_class_comes_from_the_fields(self):
        metadata,missing = work_order.cover(CLASSES,{"audio":{"channels":2,"max_sec":3.0,"loop":True},
                                                     "acceptance":["清脆的铜铃"]})
        self.assertEqual(missing,[])
        self.assertEqual(metadata["acceptance"],["【与需求一致】清脆的铜铃","【规格】2 声道，最长 3 秒，循环：是"])
        again,_ = work_order.cover(CLASSES,metadata)
        self.assertEqual(again["acceptance"],metadata["acceptance"])            # covering twice changes nothing

    def test_hand_written_class_must_be_there(self):
        _,missing = work_order.cover(CLASSES,{"audio":{"channels":1,"max_sec":1,"loop":False}})
        self.assertEqual([m[0] for m in missing],["intent"])
        self.assertIn("【与需求一致】",missing[0][2])
        # A required field nobody filled is reported by the field check; the class does not say it again.
        _,missing = work_order.cover(CLASSES,{"audio":{"max_sec":1},"acceptance":["清脆"]})
        self.assertEqual(missing,[])

    def test_declaration_is_checked(self):
        work_order.validate_sections(CLASSES)
        with self.assertRaisesRegex(ValueError,"没有声明的字段"):
            work_order.validate_sections({**CLASSES,"acceptance":[{"id":"spec","template":"{audio.rate}"}]})
        with self.assertRaisesRegex(ValueError,"acceptance"):
            work_order.validate_sections({"acceptance":[{"label":"x"}]})


class ExportTest(LibraryCase):
    def test_exports_finished_library_deliveries_only(self):
        bid = self.brief({"id":"BELL","title":"铃","acceptance":["清脆"],"metadata":{"audio":{"channels":1,"min_sec":0.1,"max_sec":2}}},
                         {"id":"ROPE","title":"绳","acceptance":["麻绳"],"metadata":{"audio":{"channels":1,"min_sec":0.1,"max_sec":2}}})
        briefs.confirm(self.db,bid)
        rows = {r["external_id"]:r for r in self.db.execute("SELECT * FROM work_items WHERE project=?",(self.pid,))}
        for key,row in rows.items():
            wav(Path(json.loads(row["metadata"])["delivery"])/f"sfx_{key.lower()}.wav")
        with store.transaction(self.db):
            self.db.execute("UPDATE work_items SET status='DONE',stage='done' WHERE id=?",(rows["BELL"]["id"],))
        target = self.outside/"export"
        self.assertEqual(library.export(self.db,self.pid,target),(1,1))
        self.assertTrue((target/"BELL"/"sfx_bell.wav").is_file())
        self.assertFalse((target/"ROPE").exists())
        self.assertEqual(library.export(self.db,self.pid,target,include_unfinished=True),(2,2))
        blocker = self.outside/"a-file"
        blocker.write_text("x")
        with self.assertRaisesRegex(ValueError,"不可写"):
            library.export(self.db,self.pid,blocker/"inside")


class ProfileTest(LibraryCase):
    def test_profile_values_and_handoff_block(self):
        studio.set_value(self.db,"company.rights_holder","示例工作室")
        studio.set_value(self.db,"audio.sample_rate",studio.parse_value("44100"))
        self.assertEqual(studio.load(self.db),{"company":{"rights_holder":"示例工作室"},"audio":{"sample_rate":44100}})
        with self.assertRaisesRegex(ValueError,"已经是一个值"):
            studio.set_value(self.db,"company.rights_holder.name","x")
        with self.assertRaisesRegex(ValueError,"键需要"):
            studio.set_value(self.db,"bad key","x")
        self.assertIn("示例工作室",handoff_brief({"stage":"x","studio_profile":studio.load(self.db)}))
        studio.unset(self.db,"company.rights_holder")
        self.assertNotIn("rights_holder",json.dumps(studio.load(self.db)))
        self.assertNotIn("工作室档案",handoff_brief({"stage":"x","studio_profile":{}}))


class CommandLineTest(LibraryCase):
    def run_cli(self, *args):
        out = subprocess.run([sys.executable,"-m","game_loop_studio","--data-dir",str(self.home),*map(str,args)],
                             capture_output=True,text=True,encoding="utf-8",timeout=120)
        self.assertEqual(out.returncode,0,out.stderr+out.stdout)
        return out.stdout

    def test_intake_to_export_without_typing_a_path_into_the_work_order(self):
        self.run_cli("studio","set","company.rights_holder","示例工作室")
        self.assertIn("示例工作室",self.run_cli("studio","show"))
        brief = self.write_brief()
        out = self.run_cli("submit-brief",self.pid,brief,"--input",f"reference={self.outside/'refs'}")
        bid = int(out.split()[1])
        shown = json.loads(self.run_cli("show-brief",bid,"--json"))
        self.assertTrue(shown["confirmable"])
        reference = next(s for s in shown["inputs"] if s["slot"]=="reference")
        self.assertEqual(len(reference["files"]),2)
        self.run_cli("add-input",bid,"docs",self.write_text("design.md","# 港口"))
        self.run_cli("confirm-brief",bid)
        row = self.db.execute("SELECT id,metadata FROM work_items WHERE external_id='BELL'").fetchone()
        wav(Path(json.loads(row["metadata"])["delivery"])/"sfx_bell.wav")
        self.db.execute("UPDATE work_items SET status='DONE',stage='done' WHERE id=?",(row["id"],))
        self.assertIn("1 项、1 个文件",self.run_cli("export",self.pid,self.outside/"out"))

    def write_brief(self):
        path = self.outside/"brief.json"
        path.write_text(json.dumps({"title":"港口","tasks":[{"id":"BELL","title":"铃","acceptance":["清脆"],
            "metadata":{"audio":{"channels":1,"min_sec":0.1,"max_sec":2}}}]},ensure_ascii=False),"utf-8")
        return path

    def write_text(self, name, text):
        path = self.outside/name
        path.write_text(text,"utf-8")
        return path


if __name__ == "__main__":
    unittest.main()

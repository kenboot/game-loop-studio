"""Certification replay: a template ships only if its standard sample runs through the real flow, checks and
reports, with recorded model replies standing in for the models."""
import json
import shutil
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

from game_loop_studio import certify,projects

ROOT = Path(__file__).resolve().parents[1]


class FilesTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def test_generated_files_are_real(self):
        written = certify.write_files(self.base,{"a.wav":{"wav":{"seconds":0.1,"amplitude":0.5}},
                                                 "b.png":{"png":{"width":6,"height":4}},
                                                 "c.json":{"json":[{"x":1}]},"d.md":{"text":"hi"}})
        self.assertEqual(len(written),4)
        with wave.open(str(self.base/"a.wav")) as w:
            self.assertEqual((w.getframerate(),w.getnframes()),(48000,4800))
        data = (self.base/"b.png").read_bytes()
        self.assertEqual(struct.unpack(">II",data[16:24]),(6,4))
        self.assertEqual(json.loads((self.base/"c.json").read_text("utf-8")),[{"x":1}])
        with self.assertRaisesRegex(ValueError,"越界"):
            certify.write_files(self.base,{"../x.md":{"text":""}})


class ShippedTemplatesTest(unittest.TestCase):
    def test_every_customer_template_is_certifiable(self):
        keys = certify.certifiable()
        self.assertIn("audio_production",keys)
        self.assertIn("ui_slicing",keys)

    def test_shipped_samples_pass(self):
        results = certify.certify_all(["audio_production","ui_slicing"])
        self.assertEqual([r["problems"] for r in results],[[],[]],certify.text(results))
        audio = results[0]
        self.assertEqual((audio["done"],audio["items"]),(4,4))
        self.assertGreater(audio["runs"]["BELL"],audio["runs"]["ROPE"])        # the clipped take went back once

    def test_declared_template_with_missing_fixture_or_review_cannot_pass(self):
        template = next(t for t in projects.templates() if t["key"]=="audio_production")
        with tempfile.TemporaryDirectory() as tmp:
            pack = Path(tmp)/"audio_production"
            shutil.copytree(template["folder"],pack)
            with mock.patch.object(projects,"templates",return_value=[{**template,"folder":pack}]):
                replies_path = pack/"certification"/"replies.json"
                replies = json.loads(replies_path.read_text("utf-8"))
                del replies["ROPE"]["mix_review"]
                replies_path.write_text(json.dumps(replies),"utf-8")
                result, = certify.certify_all()
                self.assertFalse(result["passed"])
                self.assertIn("ROPE 的 mix_review 第 1 轮缺少录制回件",result["problems"])
                (pack/"certification"/"sample.json").unlink()
                result, = certify.certify_all()
                self.assertFalse(result["passed"])
                self.assertIn("sample.json",str(result["problems"]))

    def test_a_broken_sample_fails(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)/"audio_production"
        shutil.copytree(ROOT/"workflow_packs"/"audio_production",folder,ignore=shutil.ignore_patterns("__pycache__"))
        replies = json.loads((folder/"certification"/"replies.json").read_text("utf-8"))
        replies["ROPE"]["asset_produce"] = [{"verdict":"PASS","summary":"一直削波",
                                             "files":{"rope.wav":{"wav":{"seconds":1.0,"amplitude":1.0}}}}]
        (folder/"certification"/"replies.json").write_text(json.dumps(replies,ensure_ascii=False),"utf-8")
        original = projects.templates
        template = next(t for t in original() if t["key"]=="audio_production")
        projects.templates = lambda:[{**template,"folder":folder}]
        self.addCleanup(setattr,projects,"templates",original)
        result = certify.certify("audio_production")
        self.assertFalse(result["passed"])
        self.assertTrue(any("ROPE" in p for p in result["problems"]),result["problems"])


if __name__ == "__main__":
    unittest.main()

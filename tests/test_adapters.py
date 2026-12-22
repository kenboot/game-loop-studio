import json
import os
import sys
import tempfile
import textwrap
import unittest
import zipfile
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import accounts,adapters,schema
from game_loop_studio.workflow import parse

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT/"src"/"game_loop_studio"/"verdict.schema.json"

# A stand-in agent CLI: reads the prompt on stdin, answers with a verdict that echoes the probe marker.
FAKE_TOOL = textwrap.dedent('''
    import json, re, sys
    prompt = sys.stdin.read()
    marker = re.search(r"GLS-[0-9a-f]{8}", prompt)
    if "--fail-auth" in sys.argv:
        print("Error: 401 Unauthorized. Please log in.", file=sys.stderr); sys.exit(3)
    if "--fail-quota" in sys.argv:
        print("rate_limit_error: usage limit reached, resets at 5pm", file=sys.stderr); sys.exit(4)
    answer = {"verdict":"PASS","summary":marker.group(0) if marker else "done","feedback":"","attachments":[],
              "metrics":{},"notes_for_context":""}
    print(json.dumps({"type":"result","is_error":False,"result":"好的：\\n```json\\n"+json.dumps(answer)+"\\n```",
                      "usage":{"input_tokens":120,"output_tokens":30,"cache_read_input_tokens":7}}))
''')


def fake_adapter(folder, *, extra_args=()):
    script = Path(folder)/"fake_tool.py"
    script.write_text(FAKE_TOOL,"utf-8")
    return {"id":"faketool","name":"假工具","status":"community","default_tags":["review"],
            "detect":{"paths":[sys.executable]},
            "run":{"args":["-I",str(script),*extra_args],"prompt":"stdin","model":["--model","{model}"],
                   "read_only":["--read-only"]},
            "output":{"format":"json","verdict":["structured_output","result"],"error":["is_error"],
                      "usage":{"input_tokens":"usage.input_tokens","output_tokens":"usage.output_tokens",
                               "cached_tokens":"usage.cache_read_input_tokens"}},
            "accounts":{"kinds":["api_key"],"api_key_env":"FAKE_TOOL_KEY"},
            "errors":{"quota":["usage limit"],"auth":["401"]}}


class AdapterFileTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)/"studio"

    def test_shipped_adapters_all_load(self):
        found = adapters.load(None,refresh=True)
        self.assertEqual(adapters.problems(None),[])
        for key in ("claude","gemini","qwen","grok","opencode","cursor","copilot"):
            self.assertIn(key,found)
            self.assertTrue(found[key]["install"],key)
        self.assertEqual(found["claude"]["status"],"verified")
        self.assertEqual(found["claude"]["accounts"]["home_var"],"CLAUDE_CONFIG_DIR")

    def test_bad_files_are_explained(self):
        with self.assertRaises(adapters.AdapterError) as caught:
            adapters.validate({"id":"Codex","run":{"prompt":"pipe"},"output":{"format":"xml"},
                               "accounts":{"kinds":["api_key","sso"]},"errors":{"auth":["("]}},"x.yaml")
        text = str(caught.exception)
        for words in ("id 必须","缺少 name","detect","run.prompt","output.format","accounts.kinds","api_key_env","正则"):
            self.assertIn(words,text)
        with self.assertRaises(adapters.AdapterError):
            adapters.validate({"id":"codex","name":"x","detect":{"commands":["x"]}})   # built-in id

    def test_import_yaml_and_zip_and_report_broken_ones(self):
        good = Path(self.tmp.name)/"good.yaml"
        good.write_text("id: mytool\nname: 我的工具\ndetect: {commands: [mytool]}\n","utf-8")
        bad = Path(self.tmp.name)/"bad.yaml"
        bad.write_text("id: 1\n","utf-8")
        bundle = Path(self.tmp.name)/"pack.zip"
        with zipfile.ZipFile(bundle,"w") as z:
            z.writestr("adapters/other.yml","id: other\nname: 另一个\ndetect: {commands: [other]}\n")
        added,errors = adapters.import_files(self.home,[good,bad,bundle])
        self.assertEqual(sorted(added),["另一个","我的工具"])
        self.assertEqual(len(errors),1)
        found = adapters.load(self.home)
        self.assertEqual(found["mytool"]["origin"],"本机导入")
        (adapters.user_dir(self.home)/"broken.yaml").write_text("id: [\n","utf-8")
        adapters.load(self.home,refresh=True)
        self.assertEqual(len(adapters.problems(self.home)),1)

    def test_npm_shims_resolve_to_the_real_program(self):
        npm = Path(self.tmp.name)/"npm"
        (npm/"node_modules"/"pkg"/"bin").mkdir(parents=True)
        (npm/"node_modules"/"pkg"/"bin"/"tool.exe").write_bytes(b"")
        (npm/"tool.cmd").write_text('@ECHO off\r\n"%dp0%\\node_modules\\pkg\\bin\\tool.exe"   %*\r\n',"utf-8")
        self.assertEqual(adapters.npm_target(npm/"tool.cmd"),[str((npm/"node_modules"/"pkg"/"bin"/"tool.exe").resolve())])
        (npm/"node_modules"/"pkg"/"cli.js").write_text("","utf-8")
        (npm/"js.cmd").write_text('"%_prog%"  "%dp0%\\node_modules\\pkg\\cli.js" %*\r\n',"utf-8")
        with mock.patch("shutil.which",return_value="C:\\node\\node.exe"):
            self.assertEqual(adapters.npm_target(npm/"js.cmd"),["C:\\node\\node.exe",str((npm/"node_modules"/"pkg"/"cli.js").resolve())])

    def test_outputs_are_read_in_every_format(self):
        a = adapters.validate(fake_adapter(self.tmp.name),"fake")
        log = Path(self.tmp.name)/"out.log"
        verdict = {"verdict":"REWORK","summary":"补贴图","feedback":"缺法线","attachments":[],"metrics":{},"notes_for_context":""}
        log.write_text(json.dumps({"structured_output":verdict,"usage":{"input_tokens":5,"output_tokens":2}}),"utf-8")
        self.assertEqual(adapters.parse(a,log,Path(self.tmp.name)/"none.json")["verdict"],"REWORK")
        self.assertEqual(adapters.usage(a,log),{"input_tokens":5,"output_tokens":2,"total_tokens":7})
        log.write_text(json.dumps({"is_error":True,"result":"Credit balance too low"}),"utf-8")
        with self.assertRaises(RuntimeError):
            adapters.parse(a,log,Path(self.tmp.name)/"none.json")
        text = dict(a,output={**a["output"],"format":"text"})
        log.write_text("思考中……\n最终结果：\n```json\n"+json.dumps(verdict,ensure_ascii=False)+"\n```\n谢谢","utf-8")
        self.assertEqual(adapters.parse(text,log,Path(self.tmp.name)/"none.json")["summary"],"补贴图")
        result_file = Path(self.tmp.name)/"result.json"
        result_file.write_text(json.dumps({**verdict,"verdict":"PASS"}),"utf-8")
        self.assertEqual(adapters.parse(text,log,result_file)["verdict"],"PASS")     # the file it was asked to write wins
        log.write_text("no json here","utf-8")
        with self.assertRaises(ValueError) as caught:
            adapters.parse(text,log,Path(self.tmp.name)/"none.json")
        self.assertIn("没有返回带 verdict",str(caught.exception))

    def test_command_is_built_from_the_template(self):
        a = adapters.validate(fake_adapter(self.tmp.name),"fake")
        worker = {"executable":"","model":"big","effort":""}
        folder = Path(self.tmp.name)/"run"
        folder.mkdir()
        argv,stdin = adapters.build(a,worker,{"sandbox_mode":"read-only"},"做事",folder,folder,{"metadata":{}},SCHEMA)
        self.assertEqual(argv[0],sys.executable)
        self.assertIn("--read-only",argv)
        self.assertEqual(argv[argv.index("--model")+1],"big")
        self.assertIn("result.json",stdin)
        with self.assertRaises(ValueError):
            adapters.build(a,{**worker,"effort":"high"},{},"做事",folder,folder,{"metadata":{}},SCHEMA)
        claude = adapters.load(None)["claude"]
        with mock.patch.object(adapters,"prefix",return_value=["claude.exe"]):
            argv,stdin = adapters.build(claude,{"executable":"","model":"opus","effort":"high"},{"sandbox_mode":"read-only"},
                                        "做事",folder,folder,{"metadata":{}},SCHEMA)
        self.assertEqual(argv[:4],["claude.exe","-p","--output-format","json"])
        self.assertIn("plan",argv)
        self.assertEqual(json.loads(argv[argv.index("--json-schema")+1])["type"],"object")
        self.assertIn("--effort",argv)
        self.assertIsNotNone(stdin)


class AdapterWorkerTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        folder = adapters.user_dir(self.home)
        folder.mkdir(parents=True)
        import yaml
        (folder/"faketool.yaml").write_text(yaml.safe_dump(fake_adapter(self.tmp.name),allow_unicode=True),"utf-8")
        os.environ["GLS_ACTIVE_HOME"] = str(self.home.resolve())
        self.addCleanup(os.environ.pop,"GLS_ACTIVE_HOME",None)
        adapters.load(self.home,refresh=True)
        from game_loop_studio.worker_ui import add_worker
        self.wid = add_worker(self.db,name="假工具",backend="faketool",tags=["review"])

    def test_a_tool_runs_end_to_end_through_its_adapter(self):
        from game_loop_studio.probe import probe_worker
        state,result,log = probe_worker(str(self.home),self.wid)
        self.assertEqual(state,"COMPLETED",result)
        from game_loop_studio.usage import usage_fields
        self.assertEqual(usage_fields("faketool",log)["cached_tokens"],7)

    def test_failures_are_classified_by_the_adapter(self):
        from game_loop_studio.probe import probe_worker
        import yaml
        for flag,expected in (("--fail-auth","AUTH_ERROR"),("--fail-quota","RATE_LIMITED")):
            path = adapters.user_dir(self.home)/"faketool.yaml"
            path.write_text(yaml.safe_dump(fake_adapter(self.tmp.name,extra_args=(flag,)),allow_unicode=True),"utf-8")
            adapters.load(self.home,refresh=True)
            state,_,_ = probe_worker(str(self.home),self.wid,force=True)
            self.assertEqual(state,expected,flag)

    def test_accounts_and_flows_know_the_adapter(self):
        info = accounts.support("faketool")
        self.assertEqual(info["kinds"],("api_key",))
        aid = accounts.create(self.db,self.home,"faketool","api_key","备用 Key",api_key="fake-key-0123456789abcdef")
        self.assertEqual(accounts.environment(self.db,aid),{"FAKE_TOOL_KEY":"fake-key-0123456789abcdef"})
        accounts.assign(self.db,self.wid,aid)
        ok,text = accounts.login_state(self.db,self.db.execute("SELECT * FROM workers WHERE id=?",(self.wid,)).fetchone(),self.home)
        self.assertTrue(ok)
        self.assertIn("API Key",text)
        flow = parse("""schema_version: 1
id: f
name: f
capabilities: {review: 复核}
stages:
  - {id: a, name: A, kind: agent, prompt_file: p.md, required_capabilities: [review],
     worker_routes: {faketool: {}}, transitions: {PASS: done}}
  - {id: done, name: 完成, kind: terminal}
""")
        from game_loop_studio.workflow import validate
        Path(self.tmp.name,"p.md").write_text("x","utf-8")
        import yaml
        self.assertEqual(validate(yaml.safe_dump(flow,allow_unicode=True),Path(self.tmp.name))["id"],"f")


class AdapterUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_new_worker_lists_every_tool_and_settings_page_shows_them(self):
        from game_loop_studio import worker_ui
        from game_loop_studio.ui import Window
        with tempfile.TemporaryDirectory(dir=ROOT/".test-runs") as name:
            w = Window(Path(name))
            try:
                w.error = self.fail
                dialog = worker_ui.NewWorkerDialog(w,"claude")
                keys = [dialog.kind.itemData(i) for i in range(dialog.kind.count())]
                for key in ("codex","agy","kimi","claude","gemini","grok","script"):
                    self.assertIn(key,keys)
                self.assertEqual(dialog.backend(),"claude")
                self.assertEqual(dialog.name.text(),"Claude Code")
                self.assertEqual(dialog.values()["tags"],["produce","review"])
                self.assertIn("已在本机验证",dialog.about.text())
                dialog.done(0)
                rows = [w.adapter_grid.item(n,0).text() for n in range(w.adapter_grid.rowCount())]
                self.assertIn("Claude Code",rows)
            finally:
                w.close()


if __name__ == "__main__":
    unittest.main()

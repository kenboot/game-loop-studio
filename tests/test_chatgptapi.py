import io
import json
import os
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from game_loop_studio import accounts, adapters, briefs, flows, item_import, openai_worker, runner, scheduler, schema, stage_assignment
from game_loop_studio.launcher import console_python
from game_loop_studio.model_profiles import api_codex_home,model_args


KEY = "sk-fake-studio-key-for-testing"
SCHEMA = Path(openai_worker.__file__).with_name("verdict.schema.json")
RESULT = {"verdict":"PASS","summary":"文字核对通过","feedback":"","attachments":[],"metrics":{},"notes_for_context":""}
RESPONSE = {"status":"completed","output":[{"type":"reasoning"},
    {"type":"message","role":"assistant","content":[{"type":"output_text","text":json.dumps(RESULT)}]}],
    "usage":{"input_tokens":100,"output_tokens":20,"input_tokens_details":{"cached_tokens":15},"total_tokens":120}}


class ChatGPTApiTest(unittest.TestCase):
    @unittest.skipUnless(os.name=="nt","Windows PowerShell command line transport")
    def test_long_powershell_script_uses_redirected_input(self):
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)/"输出's"
            cwd.mkdir()
            source = "#"*14_000 + "\n[IO.File]::WriteAllText('proof.txt','模型制作成功'); exit 7"
            result = openai_worker.run_shell({"argv":[],"home":str(Path.cwd()),"cwd":str(cwd)},source,15,2000)
            self.assertEqual(result["outcome"],{"type":"exit","exit_code":7})
            self.assertEqual((cwd/"proof.txt").read_text("utf-8"),"模型制作成功")

    def test_upgrade_adds_production_to_existing_default_worker(self):
        root = Path(__file__).resolve().parents[1]/".test-runs"
        root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as home:
            with closing(schema.init(home)) as db:
                db.execute("DELETE FROM settings WHERE key='chatgptapi_production_v1'")
                db.execute("""UPDATE workers SET tags='["review"]',model='gpt-6.2-astra',role='BACKUP'
                              WHERE backend='chatgptapi'""")
            with closing(schema.init(home)) as db:
                worker = scheduler.worker_roster(db,"chatgptapi")[0]
                self.assertEqual(json.loads(worker["tags"]),["produce","review"])
                self.assertEqual((worker["role"],worker["model"]),("BACKUP","gpt-6.2-astra"))

    def test_responses_request_uses_bound_key_and_structured_output(self):
        opener = Mock()
        opener.open.return_value = io.BytesIO(json.dumps(RESPONSE).encode("utf-8"))
        with patch.object(openai_worker,"build_opener",return_value=opener):
            response = openai_worker.ask(KEY,openai_worker.DEFAULT_MODEL,"长工单",json.loads(SCHEMA.read_text("utf-8")),"high")
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url,"https://api.openai.com/v1/responses")
        self.assertEqual(request.headers["Authorization"],"Bearer "+KEY)
        payload = json.loads(request.data)
        self.assertEqual(payload["input"],"长工单")
        self.assertEqual((payload["model"],payload["reasoning"]),("gpt-6.2-sol",{"effort":"high"}))
        self.assertTrue(payload["text"]["format"]["strict"])
        self.assertFalse(payload["store"])
        self.assertEqual(openai_worker.receipt(response),RESULT)
        with self.assertRaises(openai_worker.ReceiptError):
            openai_worker.receipt({**response,"status":"incomplete"})

    def test_provider_errors_classify_without_logging_credentials(self):
        adapter = adapters.get("chatgptapi")
        for code,status in ((401,"AUTH_ERROR"),(403,"AUTH_ERROR"),(429,"RATE_LIMITED")):
            with self.subTest(code=code):
                error = HTTPError(openai_worker.ENDPOINT,code,KEY,{"Retry-After":"3600"},io.BytesIO(KEY.encode()))
                stderr = io.StringIO()
                with patch.object(openai_worker,"ask",side_effect=error),patch.dict(os.environ,GLS_CHATGPTAPI_KEY=KEY), \
                        patch("sys.stdin",io.StringIO("工单")),redirect_stderr(stderr),redirect_stdout(io.StringIO()):
                    self.assertEqual(openai_worker.main(["--schema",str(SCHEMA)]),1)
                self.assertNotIn(KEY,stderr.getvalue())
                self.assertEqual(adapters.classify_failure(adapter,stderr.getvalue()),status)
                if code==429:
                    self.assertIn("3600 seconds",stderr.getvalue())

    def test_codex_handoff_api_execution_and_independent_quota(self):
        root = Path(__file__).resolve().parents[1]/".test-runs"
        root.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)/"studio"
        db = schema.init(home)
        self.addCleanup(db.close)
        db.execute("UPDATE workers SET role='PRIMARY' WHERE backend IN ('codex','chatgptapi')")
        db.execute("UPDATE workers SET tags='[\"produce\",\"review\"]' WHERE backend='codex'")
        api = scheduler.worker_roster(db,"chatgptapi")[0]
        self.assertEqual(model_args(dict(api)),["--model","gpt-6.2-sol"])
        self.assertTrue(accounts.needs_account(api))
        with patch.dict(os.environ,OPENAI_API_KEY=KEY):
            self.assertFalse(accounts.login_state(db,api,home)[0])
        aid = accounts.create(db,home,"chatgptapi","api_key","API 项目",api_key=KEY)
        accounts.assign(db,api["id"],aid)
        codex = scheduler.worker_roster(db,"codex")[0]
        with patch.dict(os.environ,GLS_CHATGPTAPI_KEY=KEY):
            self.assertNotIn("GLS_CHATGPTAPI_KEY",accounts.worker_env(db,codex))
        self.assertIsNone(codex["account"])
        self.assertEqual(adapters.executable(adapters.get("chatgptapi")),openai_worker.__file__)

        workspace = Path(tmp.name)/"delivery"
        workspace.mkdir()
        (workspace/"engineering.txt").write_text("engineering input","utf-8")
        official = workspace/"A"
        official.mkdir()
        (official/"artifact.txt").write_text("old Codex delivery","utf-8")
        pack = home/"packs"/"mixed"
        pack.mkdir(parents=True)
        (pack/"work.md").write_text("根据工单处理。","utf-8")
        workflow = pack/"workflow.yaml"
        workflow.write_text("""schema_version: 1
id: mixed
name: 混合分工
capabilities: {produce: 制作, review: 复核}
workspaces: {production: {path: '__WORKSPACE__', access: write}}
stages:
  - {id: make, name: 制作, kind: agent, workdir: production, prompt_file: work.md,
     required_capabilities: [produce], transitions: {PASS: review}}
  - {id: review, name: 文字复核, kind: agent, prompt_file: work.md, sandbox_mode: read-only,
     required_capabilities: [review], review_order: [chatgptapi, codex], transitions: {PASS: done}}
  - {id: done, name: 完成, kind: terminal}
""".replace("__WORKSPACE__",workspace.as_posix()),"utf-8")
        pid = flows.activate(db,workflow)
        stage_assignment.add(db,pid,"make","chatgptapi",{"maker":"api"})
        item_import.import_items(db,pid,[{"id":key,"title":key,"acceptance":["按工单交付"],
                                         "metadata":{"maker":"api","delivery":str(official),"outputs":["artifact.txt"]}
                                         if key=="A" else {}} for key in ("A","B","C","D")])
        for item_id in (2,3,4):
            maker = scheduler.claim(db,item_id=item_id)
            self.assertEqual(maker["worker"]["backend"],"codex")
            scheduler.finish(db,maker,"COMPLETED",{**RESULT,"summary":"Codex 已整理文字规格"},"fixture")

        check = scheduler.claim(db,item_id=1)
        self.assertEqual(check["stage"]["id"],"make")
        self.assertEqual((check["worker"]["backend"],check["worker"]["account"]),("chatgptapi",aid))
        independent = scheduler.claim(db,item_id=2)
        self.assertEqual(independent["worker"]["backend"],"codex")
        scheduler.finish(db,independent,"COMPLETED",RESULT,"fixture")
        # The local sandbox fixture performs the file operations. Only the HTTP request is faked in the API client.
        profile = api_codex_home(home)
        profile.mkdir(parents=True,exist_ok=True)
        (profile/"config.toml").write_text('[windows]\nsandbox = "unelevated"\n',"utf-8")
        cli = Path(tmp.name)/"mock_codex.py"
        cli.write_text(f"""import os, sys
from pathlib import Path

args = sys.argv
assert 'sandbox' in args and 'exec' not in args
assert Path(args[args.index('--cd') + 1]) == Path.cwd()
if os.name == 'nt':
    assert 'features.prefer_mxc=false' in args
    assert 'windows.sandbox="unelevated"' in args
assert not any(name in os.environ for name in ('CODEX_API_KEY','CODEX_ACCESS_TOKEN','GLS_CHATGPTAPI_KEY',
                                               'OPENAI_API_KEY','CODEX_WINDOWS_REGISTERED_CORE'))
assert os.environ['CODEX_HOME'] == {str(api_codex_home(home))!r}
profile = args[args.index('--permission-profile') + 1]
if profile == ':read-only':
    print('reviewed')
else:
    probe = Path('challenge.txt').is_file()
    assert profile == (':workspace' if probe else 'studio_api')
    if not probe:
        assert Path.cwd().name == 'delivery-draft'
        assert Path('artifact.txt').read_text('utf-8') == 'old Codex delivery'
        assert Path({str(official / "artifact.txt")!r}).read_text('utf-8') == 'old Codex delivery'
        assert not any({official.as_posix()!r}.casefold() in arg.replace(chr(92),'/').casefold() for arg in args)
    source = Path('challenge.txt') if probe else Path({str(workspace / "engineering.txt")!r})
    target = Path('tool-check.txt' if probe else 'artifact.txt')
    target.write_bytes(source.read_bytes())
    print(target.read_text('utf-8'))
""","utf-8")
        shim = Path(tmp.name)/"mock_api.py"
        plan = {"tasks":[{"id":"P1","title":"制作灯塔图标","instruction":"绘制灯塔图标","acceptance":["轮廓清楚"]}]}
        shim.write_text(f"""import importlib.util, json, sys
from pathlib import Path

spec = importlib.util.spec_from_file_location('openai_worker', {openai_worker.__file__!r})
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
def ask(key, model, prompt, schema, effort, *, shell=False):
    assert key == {KEY!r} and model == 'gpt-6.2-sol'
    response = {RESPONSE!r}
    result = {RESULT!r}
    if not shell:
        assert '绘制灯塔图标' in prompt
        result['notes_for_context'] = json.dumps({plan!r})
    else:
        folder = Path(sys.argv[sys.argv.index('--shell-spec')+1]).parent
        stage = json.loads((folder/'input.json').read_text('utf-8'))['stage']
        assert {KEY!r} not in json.dumps(prompt)
        if len(prompt) == 1:
            if stage == 'review':
                assert 'Codex 已整理文字规格' in prompt[0]['content'][0]['text']
            return {{**response,'output':[{{'type':'shell_call','call_id':'call_fixture','action':{{'commands':['fixture'],
                        'timeout_ms':3000,'max_output_length':1000}}}}]}}
        call = prompt[-1]
        assert call['type'] == 'shell_call_output' and call['call_id'] == 'call_fixture'
        assert call['output'][0]['outcome'] == {{'type':'exit','exit_code':0}}, call
        if stage != 'review':
            result['summary'] = call['output'][0]['stdout'].strip()
        if stage == 'make':
            result['attachments'] = ['artifact.txt']
    response['output'][1]['content'][0]['text'] = json.dumps(result)
    return response
worker.ask = ask
raise SystemExit(worker.main())
""","utf-8")
        prefix = adapters.prefix(adapters.get("chatgptapi"))
        with patch.object(runner,"cli_command",return_value=[console_python(),"-I","-X","utf8",str(cli)]), \
                patch.object(runner,"executable",return_value=console_python()), \
                patch.object(adapters,"prefix",return_value=[*prefix[:-1],str(shim)]), \
                patch.dict(os.environ,CODEX_ACCESS_TOKEN="fake-subscription-token",CODEX_WINDOWS_REGISTERED_CORE="1",
                           OPENAI_API_KEY="fake-ambient-key"):
            state,result,log = runner.execute(home,check)
            self.assertEqual(state,"COMPLETED",result)
            self.assertEqual(result["summary"],"engineering input",result)
            self.assertEqual((official/"artifact.txt").read_text("utf-8"),"engineering input")
            draft = home/"runs"/str(check["run"])/"delivery-draft"/"artifact.txt"
            self.assertEqual(result["attachments"],[str(draft)])
            record, = result["publication"]
            write = record["write_evidence"]
            self.assertEqual((record["source"], record["target"], record["state"]),
                             (str(draft),str(official/"artifact.txt"),"published"))
            self.assertEqual((write["readback"],write["sha256"]),("PASS",record["sha256"]))
            self.assertNotIn(KEY,log.read_text("utf-8"))
            scheduler.finish(db,check,state,result,log)
            self.assertEqual(tuple(db.execute("SELECT total_tokens,cached_tokens FROM executions WHERE run=?",(check["run"],)).fetchone()),(240,30))
            review = scheduler.claim(db,item_id=3)
            self.assertEqual(review["worker"]["backend"],"chatgptapi")
            state,result,log = runner.execute(home,review)
            self.assertEqual((state,result),("COMPLETED",RESULT))
            scheduler.finish(db,review,state,result,log)
            _,connection = accounts.test(home,api["id"])
            self.assertEqual(connection, ("ok","命令执行和测试文件读写通过",""))
            bid = briefs.create(db,pid,json.dumps(plan,ensure_ascii=False))
            ok,message = briefs.plan_with_agent(home,bid,api["id"])
            self.assertTrue(ok,message)

        # A 429 on the API account does not cool down the subscription worker.
        check = scheduler.claim(db,item_id=4)
        self.assertEqual(check["worker"]["backend"],"chatgptapi")
        scheduler.finish(db,check,"RATE_LIMITED",{"summary":"OpenAI API HTTP 429"},"fixture")
        fallback = scheduler.claim(db,item_id=4)
        self.assertEqual(fallback["worker"]["backend"],"codex")

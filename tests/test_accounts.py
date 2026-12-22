import os
import sys
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import accounts,schema
from game_loop_studio.runner import worker_environment

ROOT = Path(__file__).resolve().parents[1]
QUOTA_429 = ('error: Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 97h52m5s.\n'
             'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429): Individual quota reached."}')


class AccountTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.ids = {r["backend"]:r["id"] for r in self.db.execute("SELECT id,backend FROM workers")}

    @unittest.skipUnless(sys.platform=="win32","Windows data protection")
    def test_api_keys_are_encrypted_at_rest(self):
        blob = accounts.protect("sk-test-0123456789abcdef")
        self.assertTrue(blob.startswith("dpapi:"))
        self.assertNotIn("0123456789",blob)
        self.assertEqual(accounts.unprotect(blob),"sk-test-0123456789abcdef")
        self.assertEqual(accounts.masked("sk-test-0123456789abcdef"),"…cdef")

    def test_each_backend_gets_its_own_login_or_key(self):
        codex = accounts.create(self.db,self.home,"codex","oauth","工作室账号")
        kimi = accounts.create(self.db,self.home,"kimi","oauth","海外账号",region="global")
        agy = accounts.create(self.db,self.home,"agy","api_key","备用 Key",api_key="AIzaFakeKeyForTests0123456789")
        codex_env = accounts.environment(self.db,codex)
        self.assertTrue(Path(codex_env["CODEX_HOME"]).is_dir())
        self.assertIn("accounts",codex_env["CODEX_HOME"])
        self.assertIn("KIMI_CODE_HOME",accounts.environment(self.db,kimi))
        self.assertEqual(accounts.environment(self.db,agy),{"GEMINI_API_KEY":"AIzaFakeKeyForTests0123456789"})
        self.assertEqual(accounts.environment(self.db,None),{})
        # The default Antigravity login strips API keys; an API-key account puts its own back.
        with mock.patch.dict(os.environ,{"GEMINI_API_KEY":"from-shell"}):
            self.assertNotIn("GEMINI_API_KEY",worker_environment("agy"))
            self.assertEqual(worker_environment("agy",accounts.environment(self.db,agy))["GEMINI_API_KEY"],
                             "AIzaFakeKeyForTests0123456789")
        stored = self.db.execute("SELECT secret,hint FROM accounts WHERE id=?",(agy,)).fetchone()
        self.assertNotIn("FakeKey",stored["secret"])
        self.assertEqual(stored["hint"],"…6789")

    def test_bad_requests_are_explained(self):
        cases = [(("kimi","api_key","x"),{},"不支持"),(("kimi","oauth","x"),{},"地区"),
                 (("agy","api_key","x"),{"api_key":"short"},"格式"),(("agy","oauth","x"),{},"不支持"),
                 (("codex","oauth",""),{},"名字")]
        for args,kwargs,words in cases:
            with self.assertRaises(ValueError) as caught:
                accounts.create(self.db,self.home,*args,**kwargs)
            self.assertIn(words,str(caught.exception))
        accounts.create(self.db,self.home,"codex","oauth","A")
        with self.assertRaises(ValueError):
            accounts.create(self.db,self.home,"codex","oauth","A")

    def test_switching_clears_stale_blocks_and_guards_removal(self):
        aid = accounts.create(self.db,self.home,"codex","oauth","备用")
        wid = self.ids["codex"]
        self.db.execute("UPDATE workers SET auth_error=1,cooldown=?,error='quota' WHERE id=?",(time.time()+3600,wid))
        self.assertIn("备用",accounts.assign(self.db,wid,aid))
        row = self.db.execute("SELECT account,auth_error,cooldown FROM workers WHERE id=?",(wid,)).fetchone()
        self.assertEqual((row["account"],row["auth_error"],row["cooldown"]),(aid,0,0))
        with self.assertRaises(ValueError):
            accounts.assign(self.db,self.ids["kimi"],aid)          # wrong backend
        with self.assertRaises(ValueError):
            accounts.remove(self.db,aid)                           # still in use
        accounts.assign(self.db,wid,None)
        accounts.remove(self.db,aid)
        self.assertEqual(accounts.listing(self.db,"codex"),[])

    def test_results_are_classified_with_advice(self):
        verdict,meaning,advice = accounts.classify("FAILED",QUOTA_429)
        self.assertEqual(verdict,"quota")
        self.assertIn("97h52m5s",meaning)
        self.assertIn("新增另一个账号",advice)
        self.assertEqual(accounts.classify("AUTH_ERROR","401 Unauthorized")[0],"auth")
        self.assertEqual(accounts.classify("FAILED","Not logged in")[0],"auth")
        self.assertEqual(accounts.classify("TIMEOUT","")[0],"network")
        self.assertEqual(accounts.classify("FAILED","getaddrinfo ENOTFOUND api")[0],"network")
        self.assertEqual(accounts.classify("COMPLETED","")[0],"ok")

    def test_login_plans_name_the_right_command(self):
        exe = sys.executable
        with mock.patch("game_loop_studio.runner.executable",return_value=exe):
            codex = self.db.execute("SELECT * FROM workers WHERE backend='codex'").fetchone()
            command,steps,_ = accounts.login_plan(codex)
            self.assertEqual(command[1:],["login"])
            self.assertEqual(accounts.login_plan(codex,device=True)[0][1:],["login","--device-auth"])
            kimi_account = accounts.load(self.db,accounts.create(self.db,self.home,"kimi","oauth","K",region="global"))
            kimi = self.db.execute("SELECT * FROM workers WHERE backend='kimi'").fetchone()
            self.assertEqual(accounts.login_plan(kimi,kimi_account)[0][1:],["login","--region","global"])
            agy = self.db.execute("SELECT * FROM workers WHERE backend='agy'").fetchone()
            command,steps,_ = accounts.login_plan(agy)
            self.assertEqual(command,[exe])
            self.assertTrue(any("/logout" in s for s in steps))
        with mock.patch("game_loop_studio.runner.executable",return_value=None):
            with self.assertRaises(ValueError):
                accounts.login_plan(codex)

    def test_connection_check_follows_the_account(self):
        fake = Path(self.tmp.name)/"codex.exe"
        fake.touch()
        def status(args,**options):
            marker=Path(options["env"]["CODEX_HOME"])/"signed-in"
            return subprocess.CompletedProcess(args,0,stdout="Logged in using ChatGPT" if marker.exists() else "Not logged in",stderr="")
        run=mock.patch.object(subprocess,"run",side_effect=status)
        run.start()
        self.addCleanup(run.stop)
        self.db.execute("UPDATE workers SET executable=? WHERE backend='codex'",(str(fake),))
        aid = accounts.create(self.db,self.home,"codex","oauth","新号")
        accounts.assign(self.db,self.ids["codex"],aid)
        steps,(verdict,meaning,advice) = accounts.test(self.home,self.ids["codex"],call=False)
        self.assertEqual(verdict,"auth")
        self.assertIn("登录",advice)
        self.assertIn(("登录",False,"未登录"),steps)
        original=Path(accounts.environment(self.db,aid)["CODEX_HOME"])
        (original/"signed-in").write_text("1")
        steps,(verdict,_,_) = accounts.test(self.home,self.ids["codex"],call=False)
        self.assertEqual(verdict,"login")
        self.assertIn(("登录",True,"已用 ChatGPT 账号登录"),steps)
        accounts.assign(self.db,self.ids["codex"],None)
        accounts.remove(self.db,aid)
        new=accounts.create(self.db,self.home,"codex","oauth","另一个账号")
        accounts.assign(self.db,self.ids["codex"],new)
        self.assertNotEqual(accounts.environment(self.db,new)["CODEX_HOME"],str(original))
        self.assertTrue((original/"signed-in").is_file())
        self.assertEqual(accounts.test(self.home,self.ids["codex"],call=False)[1][0],"auth")

    @unittest.skipUnless(os.name=="nt","Windows npm 安装目录")
    def test_npm_wrapper_requires_and_resolves_native_codex(self):
        from game_loop_studio import runner
        npm=Path(self.tmp.name)/"npm"
        npm.mkdir()
        wrapper=npm/"codex.cmd"
        wrapper.touch()
        with mock.patch.dict(os.environ,{"LOCALAPPDATA":str(npm)}), \
             mock.patch.object(runner.shutil,"which",side_effect=lambda name:str(wrapper) if name=="codex.cmd" else None), \
             mock.patch.object(runner.platform,"machine",return_value="AMD64"), \
             mock.patch.object(subprocess,"run",side_effect=AssertionError("不能启动模型")):
            self.assertIsNone(runner.executable("codex",str(wrapper)))
            self.assertEqual(accounts.test(self.home,self.ids["codex"])[1][0],"missing")
            native=npm/"node_modules/@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/codex/codex.exe"
            native.parent.mkdir(parents=True)
            native.touch()
            self.assertEqual(runner.cli_command({"backend":"codex","executable":""}),[str(native)])
            current = native.parents[1]/"bin"/"codex.exe"
            current.parent.mkdir()
            current.touch()
            desktop = npm/"OpenAI/Codex/bin/cached/codex.exe"
            desktop.parent.mkdir(parents=True)
            desktop.touch()
            with mock.patch.object(runner.shutil,"which",side_effect={"codex.cmd":str(wrapper),"codex.exe":str(desktop)}.get):
                self.assertEqual(runner.executable("codex"),str(current))
                self.assertEqual(runner.executable("codex",str(desktop)),str(desktop))

    def test_health_shows_failed_step_and_preserves_live_state(self):
        from game_loop_studio import health
        from game_loop_studio.runner import CODEX_CORE_ERROR
        self.db.execute("UPDATE workers SET role='PRIMARY'")
        now = time.time()
        for backend,status,reason,called,folder in (
                ("codex","LAUNCH_ERROR",CODEX_CORE_ERROR,0,self.home/"probes"/"a"),
                ("agy","TOOL_DENIED","权限受限（read_file）",1,self.home/"planning"/"10"/"b")):
            self.db.execute("""INSERT INTO executions(worker,backend,model,started,updated,finished,state,activity,called,source_dir)
                VALUES(?,?,'',?,?,?,?,?,?,?)""",(self.ids[backend],backend,now,now,now,status,reason,called,str(folder)))
        def current():
            return health.subscription_states(self.db,self.db.execute("SELECT * FROM workers"))
        states = current()
        self.assertEqual(states["Codex"][0],"上次命令启动失败")
        self.assertIn("测试命令执行",states["Codex"][1])
        self.assertEqual(health.light(states["Codex"][0]),"red")
        self.assertIn("任务书 #10 规划",states["Antigravity"][1])
        self.assertIn("read_file",states["Antigravity"][1])
        self.db.execute("UPDATE workers SET cooldown=?,error='工具权限受限：read_file' WHERE backend='agy'",(now+300,))
        self.assertEqual(current()["Antigravity"][0],"冷却中")

    def test_probe_result_stays_with_the_account_that_answered(self):
        from game_loop_studio import runner,probe
        wid=self.ids["codex"]
        before=accounts.create(self.db,self.home,"codex","oauth","第一个")
        after=accounts.create(self.db,self.home,"codex","oauth","第二个")
        accounts.assign(self.db,wid,before)
        def switch(*args,expected_account,**kwargs):
            self.assertEqual(expected_account,before)
            accounts.assign(self.db,wid,after)
            self.db.execute("UPDATE workers SET auth_error=1 WHERE id=?",(wid,))
            return "COMPLETED",{"summary":"模拟应答"},None
        with mock.patch.object(runner,"executable",return_value="mock.exe"), \
             mock.patch.object(accounts,"login_state",return_value=(True,"已登录")), \
             mock.patch.object(probe,"probe_worker",side_effect=switch):
            self.assertEqual(accounts.test(self.home,wid)[1][0],"unknown")
        self.assertEqual(accounts.load(self.db,before)["state"],"ok")
        self.assertEqual(accounts.load(self.db,after)["state"],"")
        self.assertEqual(self.db.execute("SELECT auth_error FROM workers WHERE id=?",(wid,)).fetchone()[0],1)

    def test_text_probe_preserves_command_rest_and_late_errors_preserve_quota(self):
        from game_loop_studio import probe,runner,scheduler
        from game_loop_studio.assignments import availability,CODEX_CORE_ERROR
        worker_id = self.ids["codex"]
        self.db.execute("UPDATE workers SET role='PRIMARY' WHERE id=?",(worker_id,))
        now = time.time()
        error = "启动失败：Codex 命令进程未启动："+CODEX_CORE_ERROR
        def worker():
            return scheduler.worker_roster(self.db,"codex")[0]
        scheduler.rest_for_environment(self.db,worker_id,error,now)
        with mock.patch.object(runner,"executable",return_value="codex.exe"), \
             mock.patch.object(accounts,"login_state",return_value=(True,"已登录")), \
             mock.patch.object(probe,"probe_worker",return_value=("COMPLETED",{"summary":"测试通过"},None)):
            accounts.test(self.home,worker_id,tools=False)
            self.assertIn("启动失败",availability(worker()))
            self.assertEqual(availability(worker(),planning=True),"")
            accounts.test(self.home,worker_id,tools=True)
            self.assertEqual(availability(worker()),"")
        w = worker()
        accounts.record_block(self.db,w,accounts.claimed_pool(w),"RATE_LIMITED",now+7200,"服务商限流",now)
        scheduler.rest_for_environment(self.db,worker_id,error,now+1)
        self.assertIn("限流",availability(worker(),planning=True))
        self.assertEqual(worker()["cooldown"],now+7200)

    @unittest.skipUnless(os.name=="nt","Windows 登录窗口")
    def test_login_and_api_key_follow_the_selected_native_program(self):
        from game_loop_studio import runner
        native=Path(self.tmp.name)/"selected worker.exe"
        native.touch()
        wid=self.ids["codex"]
        self.db.execute("UPDATE workers SET executable=? WHERE id=?",(str(native),wid))
        oauth=accounts.create(self.db,self.home,"codex","oauth","工作室账号")
        account=accounts.load(self.db,oauth)
        worker=self.db.execute("SELECT * FROM workers WHERE id=?",(wid,)).fetchone()
        with mock.patch.object(runner,"worker_environment",side_effect=lambda backend,overrides:overrides), \
             mock.patch.object(subprocess,"Popen") as launch:
            accounts.open_login(self.db,worker,account)
            self.assertEqual(launch.call_args.args[0],[str(native),"login"])
            self.assertEqual(launch.call_args.kwargs["env"]["CODEX_HOME"],account["home"])
        with mock.patch.object(runner,"worker_environment",side_effect=lambda backend,overrides:overrides), \
             mock.patch.object(subprocess,"run",return_value=subprocess.CompletedProcess([],0,"ok","")) as save:
            aid=accounts.create(self.db,self.home,"codex","api_key","测试 Key",api_key="mock-key-only-123456789",executable_path=str(native))
            self.assertEqual(save.call_args.args[0],[str(native),"login","--with-api-key"])
            self.assertEqual(save.call_args.kwargs["env"]["CODEX_HOME"],accounts.load(self.db,aid)["home"])
            self.assertEqual(accounts.environment(self.db,aid),save.call_args.kwargs["env"])
            self.assertTrue(Path(accounts.environment(self.db,aid)["CODEX_HOME"]).is_relative_to(self.home/"accounts"))


class AccountDialogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_add_use_and_test_from_the_dialog(self):
        from PySide6.QtWidgets import QDialog
        from game_loop_studio import account_ui
        from game_loop_studio.ui import Window
        with tempfile.TemporaryDirectory(dir=ROOT/".test-runs") as name:
            w = Window(Path(name))
            try:
                w.error = self.fail
                wid = w.db.execute("SELECT id FROM workers WHERE backend='agy'").fetchone()[0]
                dialog = account_ui.AccountDialog(w,wid)
                self.assertEqual(dialog.list.count(),1)                 # this computer's default login
                self.assertEqual(dialog.login_button.text(),"切换 Google 账号")
                def fill(new):
                    new.label.setText("AI Studio Key")
                    new.key.setText("AIzaFakeKeyForTests0123456789")
                    return QDialog.DialogCode.Accepted
                with mock.patch.object(account_ui.NewAccountDialog,"exec",fill):
                    dialog.add_button.click()
                self.assertEqual(dialog.list.count(),2)
                self.assertIn("AI Studio Key",dialog.list.currentItem().text())
                self.assertFalse(dialog.login_button.isEnabled())       # API keys need no login
                dialog.use_button.click()
                self.assertIsNotNone(w.db.execute("SELECT account FROM workers WHERE id=?",(wid,)).fetchone()[0])
                self.assertIn("正在使用",dialog.list.currentItem().text())
                result = ([("程序",True,"agy.exe"),("登录",True,"使用 API Key（…6789）"),("真实调用",False,"RATE_LIMITED")],
                          accounts.classify("RATE_LIMITED",QUOTA_429))
                with mock.patch.object(account_ui.accounts,"test",return_value=result):
                    dialog.test_button.click()
                    dialog.future.result(timeout=10)
                    dialog.poll()
                self.assertIn("额度已用完",dialog.result_title.text())
                self.assertIn("✗ 真实调用",dialog.steps.text())
                self.assertIn("新增另一个账号",dialog.hint.text())
                dialog.done(0)
                self.assertIn("AI Studio Key",w.workers.item(
                    next(n for n in range(w.workers.rowCount()) if w.workers.item(n,0).data(256)==wid),1).text())
            finally:
                w.close()


if __name__ == "__main__":
    unittest.main()

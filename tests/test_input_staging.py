import hashlib
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import yaml
from game_loop_studio import briefs, customer, flows, input_staging, library, packs, scheduler, schema, store


class ImportTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)/"studio"
        self.source = Path(temp.name)/"spec.txt"
        self.source.write_text("first","utf-8")
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)

    def single_slot(self):
        pid,bid = customer.start(self.db,self.home,"audio_production","音效","需求")
        path = Path(self.db.execute("SELECT path FROM projects WHERE id=?",(pid,)).fetchone()[0])
        flow = yaml.safe_load(path.read_text("utf-8"))
        next(s for s in flow["inputs"] if s["id"]=="docs")["many"] = False
        flows.activate(self.db,path,source=yaml.safe_dump(flow,allow_unicode=True),write=True)
        return bid

    def test_dispatch_during_original_copy(self):
        pid = packs.demo(self.db,self.home)
        store.set_paused(self.db,pid,False)
        self.db.execute("PRAGMA busy_timeout=250")
        self.source.write_bytes(b"abcd"*(4*1024*1024))
        entered,release = threading.Event(),threading.Event()
        real_open = Path.open
        source = self.source

        def open_file(path, *args, **kwargs):
            stream = real_open(path,*args,**kwargs)
            if path==source and args==("rb",):
                read = stream.read
                def pause_after_first_block(size):
                    if stream.tell() and not entered.is_set():
                        entered.set()
                        if not release.wait(30):
                            raise TimeoutError("dispatch did not finish during copy")
                    return read(size)
                stream.read = pause_after_first_block
            return stream

        def start():
            with closing(store.connect(self.home)) as db:
                return customer.start(db,self.home,"audio_production","音效","需求",{"docs":[source]})

        with patch.object(Path,"open",open_file), ThreadPoolExecutor(1) as pool:
            future = pool.submit(start)
            try:
                self.assertTrue(entered.wait(20))
                input_staging.recover(self.db)
                self.assertEqual(self.db.execute("SELECT count(*) FROM projects").fetchone()[0],1)
                self.assertIsNotNone(scheduler.claim(self.db))
            finally:
                release.set()
            _,bid = future.result(30)
        row, = library.brief_inputs(self.db,bid)
        self.assertEqual(row["size"],16*1024*1024)
        with source.open("rb") as original, Path(row["path"]).open("rb") as saved:
            self.assertEqual(hashlib.file_digest(original,"sha256").hexdigest(),row["sha256"])
            self.assertEqual(hashlib.file_digest(saved,"sha256").hexdigest(),row["sha256"])

    def test_replacement_rolls_back_without_losing_old_file(self):
        bid = self.single_slot()
        old, = library.attach(self.db,bid,"docs",[self.source])
        self.source.write_text("second","utf-8")
        with patch.object(briefs,"refresh",side_effect=ValueError("preview failed")), self.assertRaises(ValueError):
            library.attach(self.db,bid,"docs",[self.source])
        self.assertEqual(library.by_slot(self.db,bid)["docs"],[old])
        self.assertEqual(Path(old).read_bytes(),b"first")
        self.assertEqual(list((self.home/"library").rglob("spec.txt")),[Path(old)])
        new, = library.attach(self.db,bid,"docs",[self.source])
        self.assertFalse(Path(old).exists())
        self.assertEqual(Path(new).read_bytes(),b"second")
        self.assertEqual(Path(new).name,"spec.txt")

    def test_detach_respects_outer_transaction_rollback(self):
        bid = self.single_slot()
        saved, = library.attach(self.db,bid,"docs",[self.source])
        row, = library.brief_inputs(self.db,bid)
        with self.assertRaisesRegex(ValueError,"abort"), store.transaction(self.db):
            library.detach(self.db,row["id"])
            raise ValueError("abort")
        input_staging.recover(self.db)
        self.assertEqual(library.by_slot(self.db,bid)["docs"],[saved])
        self.assertTrue(Path(saved).is_file())

    def test_replace_a_single_file_registered_by_an_older_version(self):
        bid = self.single_slot()
        brief = library.draft_for_inputs(self.db,bid)
        old = library.root(self.home,brief["flow_key"])/"inputs"/f"brief-{bid}"/"docs"/self.source.name
        old.parent.mkdir(parents=True)
        old.write_bytes(b"legacy")
        self.db.execute("""INSERT INTO library_inputs(project,brief,slot,name,sha256,size,path,source,added)
            VALUES(?,?,'docs',?,?,6,?,'cli',0)""",(brief["project"],bid,old.name,library.digest(old),str(old)))
        new, = library.attach(self.db,bid,"docs",[self.source])
        self.assertFalse(old.exists())
        self.assertEqual(Path(new).read_bytes(),self.source.read_bytes())
        self.assertEqual(library.by_slot(self.db,bid)["docs"],[new])

    def test_source_changing_during_copy_rejects_the_batch(self):
        source = self.source
        real_open = Path.open
        def open_file(path,*args,**kwargs):
            stream = real_open(path,*args,**kwargs)
            if path==source and args==("rb",):
                read = stream.read
                def changing(size):
                    if stream.tell()==0:
                        with real_open(source,"ab") as other:
                            other.write(b"changed")
                    return read(size)
                stream.read = changing
            return stream
        with patch.object(Path,"open",open_file), self.assertRaisesRegex(ValueError,"原文件发生变化"):
            customer.start(self.db,self.home,"audio_production","音效","需求",{"docs":[self.source]})
        self.assertEqual(self.db.execute("SELECT count(*) FROM projects").fetchone()[0],0)
        self.assertFalse(any((self.home/"library").glob(".input-import-*")))

    def test_draft_closed_during_staging_rejects_the_attachment(self):
        bid = self.single_slot()
        original_copy = input_staging.copy_input
        def copying(source, target):
            with closing(store.connect(self.home)) as other:
                briefs.discard(other,bid)
            return original_copy(source,target)
        with patch.object(input_staging,"copy_input",copying), self.assertRaisesRegex(ValueError,"待确认"):
            library.attach(self.db,bid,"docs",[self.source])
        self.assertEqual(library.by_slot(self.db,bid),{})
        self.assertEqual(list((self.home/"library").glob(".input-import-*")),[])

    def test_simultaneous_imports_keep_both_same_named_originals(self):
        _,bid = customer.start(self.db,self.home,"audio_production","音效","需求")
        second = self.source.parent/"another"/self.source.name
        second.parent.mkdir()
        second.write_bytes(b"second")
        ready = threading.Barrier(2)
        copy = input_staging.copy_input
        def stage(source,target):
            result = copy(source,target)
            ready.wait(20)
            return result
        def attach(source):
            with closing(store.connect(self.home)) as db:
                return library.attach(db,bid,"docs",[source])
        with patch.object(input_staging,"copy_input",stage), ThreadPoolExecutor(2) as pool:
            list(pool.map(attach,[self.source,second]))
        saved = library.brief_inputs(self.db,bid)
        self.assertEqual({r["name"] for r in saved},{"spec.txt","spec-2.txt"})
        self.assertEqual({Path(r["path"]).read_bytes() for r in saved},{b"first",b"second"})

    def test_failed_cli_submission_leaves_no_draft_or_registered_file(self):
        pid,bid = customer.start(self.db,self.home,"audio_production","音效","需求")
        before = [row["id"] for row in briefs.pending(self.db,pid)]
        result = subprocess.run([sys.executable,"-m","game_loop_studio","--data-dir",str(self.home),"submit-brief",
                                 str(pid),str(self.source),"--input",f"docs={self.source}","--input","docs=missing.txt"],
                                capture_output=True,timeout=30)
        self.assertNotEqual(result.returncode,0)
        self.assertIn(b"missing.txt",result.stdout+result.stderr)
        self.assertEqual([row["id"] for row in briefs.pending(self.db,pid)],before)
        self.assertEqual(library.by_slot(self.db,bid),{})
        self.assertFalse(any((self.home/"library").glob(".input-import-*")))

    def test_restart_cleans_only_uncommitted_files(self):
        bid = self.single_slot()
        old, = library.attach(self.db,bid,"docs",[self.source])
        self.source.write_text("second","utf-8")
        child = """
import os,sys
from pathlib import Path
from game_loop_studio import flows,library,store
home,bid,path,mode=sys.argv[1:]
db=store.connect(home)
pid=db.execute('SELECT project FROM briefs WHERE id=?',(int(bid),)).fetchone()[0]
with library.stage_inputs(db,flows.project_flow(db,pid),{'docs':[Path(path)]}) as staged:
    if mode=='copy':
        os._exit(37)
    with store.transaction(db):
        library.register_inputs(db,int(bid),staged)
        if mode=='publish':
            os._exit(37)
    os._exit(37)
"""
        for mode in ("copy","publish","committed"):
            with self.subTest(mode=mode):
                result = subprocess.run([sys.executable,"-c",child,str(self.home),str(bid),str(self.source),mode],
                                        capture_output=True,timeout=45)
                self.assertEqual(result.returncode,37,result.stderr)
                with closing(schema.init(self.home)) as db:
                    row, = library.brief_inputs(db,bid)
                current = Path(row["path"])
                self.assertEqual(current.read_bytes(),b"second" if mode=="committed" else b"first")
                self.assertEqual(Path(old).exists(),mode!="committed")
                self.assertEqual(list((self.home/"library").rglob("spec.txt")),[current])
                self.assertEqual(list((self.home/"library").glob(".input-import-*")),[])

    def test_crash_during_new_batch_publication_keeps_only_committed_group(self):
        child = """
import os,sys
from pathlib import Path
from unittest.mock import patch
from game_loop_studio import customer,input_staging,library,store
home,source,mode=sys.argv[1:]
db=store.connect(home)
register=library.register_inputs
reconcile=input_staging.reconcile
def publish(*args,**kwargs):
    result=register(*args,**kwargs)
    if mode=='before': os._exit(38)
    return result
def cleanup(db,folder):
    if (folder/'group.json').exists(): os._exit(38)
    return reconcile(db,folder)
with patch.object(library,'register_inputs',publish),patch.object(input_staging,'reconcile',cleanup):
    customer.start(db,Path(home),'audio_production','新批','需求',{'docs':[Path(source)]})
"""
        for mode in ("before","after"):
            result = subprocess.run([sys.executable,"-c",child,str(self.home),str(self.source),mode],
                                    capture_output=True,timeout=45)
            self.assertEqual(result.returncode,38,result.stderr)
            with closing(schema.init(self.home)) as db:
                groups = list(db.execute("SELECT flow_key FROM projects"))
                self.assertEqual(len(groups),int(mode=="after"))
                self.assertEqual({p.name for p in (self.home/"library").iterdir()},{g[0] for g in groups})
                self.assertEqual({p.name for p in (self.home/"packs").iterdir()},{g[0] for g in groups})
                self.assertFalse(any(self.home.rglob(".gls-preparing")))
                if groups:
                    saved, = db.execute("SELECT path FROM library_inputs").fetchone()
                    self.assertEqual(Path(saved).read_bytes(),self.source.read_bytes())

"""Exercise real, non-fast-forward Git pushes to the private state branch."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from transport import checkpoint


class ConcurrentCheckpointTests(unittest.TestCase):
    def git(self, folder, *args):
        return subprocess.check_output(["git","-C",str(folder),*args],stderr=subprocess.PIPE).decode().strip()

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base=Path(self.tmp.name)
        self.remote=base/"remote.git"
        self.source=base/"publisher"
        self.peer=base/"editor"
        self.git(base,"init","-q","--bare","--initial-branch=main",str(self.remote))
        self.git(base,"clone","-q",str(self.remote),str(self.source))
        self.config(self.source)
        (self.source/"initial").write_text("base",encoding="utf-8")
        self.git(self.source,"add","initial")
        self.git(self.source,"commit","-qm","initial")
        self.git(self.source,"push","-q","origin","main")
        self.git(base,"clone","-q",str(self.remote),str(self.peer))
        self.config(self.peer)

    def config(self,folder):
        self.git(folder,"config","user.name","Test")
        self.git(folder,"config","user.email","test@example.invalid")

    def peer_push(self,filename):
        (self.peer/filename).write_text("concurrent",encoding="utf-8")
        self.git(self.peer,"add",filename)
        self.git(self.peer,"commit","-qm","concurrent edit")
        self.git(self.peer,"push","-q","origin","main")

    def test_preserves_unrelated_new_commit(self):
        self.peer_push("new-review")
        checkpoint(self.source,self.source/"delivery.json",{"status":"approved"})
        self.assertEqual(self.git(self.remote,"show","main:new-review"),"concurrent")
        self.assertEqual(json.loads(self.git(self.remote,"show","main:delivery.json")),{"status":"approved"})

    def test_hold_if_remote_modified_same_delivery(self):
        self.peer_push("delivery.json")
        with self.assertRaisesRegex(RuntimeError,"reconcile"):
            checkpoint(self.source,self.source/"delivery.json",{"status":"approved"})
        self.assertEqual(self.git(self.remote,"show","main:delivery.json"),"concurrent")

if __name__=="__main__":unittest.main()

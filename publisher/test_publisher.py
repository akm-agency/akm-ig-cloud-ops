import json
import os
import subprocess
import tempfile
import unittest
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import runner as r
from pult import supplement
from transport import Radar, git, seal, unseal


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.at = r.timestamp("2026-12-06T12:08:00+03:00")
        self.folder = self.root / "cloud_state/posts/acct/cloud-20261206-a"
        (self.folder / "slides").mkdir(parents=True)
        (self.folder / "slides/01.jpg").write_bytes(b"\xff\xd8\xffabc\xff\xd9")
        self.doc = {"id":self.folder.name, "account":"acct", "slides":["slides/01.jpg"],
                    "caption":"Original caption", "score":8, "status":"ready", "requires_approval":True,
                    "created_at":"2026-12-06T08:00:00+03:00"}
        self.path = self.folder / "publish.json"
        self.path.write_text(json.dumps(self.doc))
        self.job = r.Job(self.root, self.path)
        self.stamp = r.qa.fingerprint("acct",self.doc['caption'],self.job.hashes,identity=['panel',self.job.key])
        self.reg = self.start(patch.object(r.qa,'registry',return_value={self.stamp:self.job.hashes}))
        self.dec = {"decision":"approved", "at":"2026-12-06T11:05:00+03:00",
                    "slot":"2026-12-06 12:05", "by":"editor", "cloud_version":self.job.version}
        self.maps = {"decisions":{self.job.key:self.dec},"edits":{}}
        self.radar = Mock()
        self.radar.inbox.return_value = self.maps
        self.accounts = {"acct":{"username":"acct"}}
        self.events = []
        def save(root, path, state):
            self.events.append("checkpoint-attempt" if "attempt" in state else "checkpoint-state")
            path.write_text(json.dumps(state))
        self.saver = self.start(patch.object(r, "checkpoint", side_effect=save))
        self.start(patch.object(r, "now", return_value=self.at))
        self.meta = self.start(patch.object(r, "Meta")).return_value
        self.meta.prepare.return_value = "c1"
        self.meta.status.return_value = "FINISHED"
        self.meta.recent.return_value = []
        self.meta.get.return_value = {"id":"m1","permalink":"https://www.instagram.com/p/abc/",
                                      "timestamp":self.at.isoformat()}
        def publish(cid):
            self.assertEqual("c1", cid)
            self.assertEqual(json.loads(self.job.file.read_text())["attempt"]["container"],cid)
            self.events.append("media_publish")
            return "m1"
        self.meta.publish.side_effect = publish
        self.start(patch.object(r,"signed_slides",return_value=["https://example.test/one"]))

    def start(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def tick(self, at=None):
        r.tick_job(self.job,self.radar,self.accounts,at or self.at)

    def test_missing_quality_review_blocks_before_prepare(self):
        self.reg.return_value = {}
        self.tick()
        self.meta.prepare.assert_not_called()
        self.meta.publish.assert_not_called()
        self.assertIn("QC:", self.job.state["notice"])

    def test_slide_change_before_publish(self):
        def changed(*args):
            self.job.slides[0].write_bytes(b"changed")
            return "c1"
        self.meta.prepare.side_effect=changed
        self.tick()
        self.meta.publish.assert_not_called()

    def test_publish_after_checkpoint_and_only_once(self):
        self.tick()
        self.assertLess(self.events.index("checkpoint-attempt"),self.events.index("media_publish"))
        self.assertEqual("published",self.job.state["status"])
        self.assertEqual("m1",self.job.state["media_id"])
        self.tick()
        self.meta.publish.assert_called_once()

    def test_only_human_approved_for_exact_version_at_slot(self):
        for field, invalid in [("decision","reject"),("cloud_version","old"),("by",""),
                               ("slot","2026-12-05 12:05"),("slot","2026-12-07 12:05")]:
            with self.subTest(field=field,invalid=invalid):
                with patch.dict(self.dec,{field:invalid}):
                    self.tick()
        self.meta.prepare.assert_not_called()
        self.meta.publish.assert_not_called()

    def test_late_slot_and_collision_require_new_slot(self):
        self.tick(self.at + timedelta(hours=2))
        self.assertIn("пропущен",self.job.state["notice"])
        self.maps["decisions"]["acct__local-stock"] = dict(self.dec)
        self.tick()
        self.assertIn("занят",self.job.state["notice"])
        self.meta.publish.assert_not_called()

    def test_inbox_rechecked_after_processing_and_after_durable_claim(self):
        revoked = deepcopy(self.maps)
        revoked["decisions"][self.job.key]["decision"] = "unapprove"
        self.radar.inbox.side_effect = [self.maps,self.maps,revoked]
        self.tick()
        self.meta.prepare.assert_called_once()
        self.meta.publish.assert_not_called()
        self.assertNotIn("attempt",self.job.state)

    def test_no_publish_when_checkpoint_failed(self):
        def fail(root, path, state):
            if "attempt" in state:
                raise RuntimeError("remote git conflict")
        self.saver.side_effect = fail
        with self.assertRaises(RuntimeError):
            self.tick()
        self.meta.publish.assert_not_called()

    def test_lost_publish_response_reconciles_existing_container(self):
        self.meta.publish.side_effect = r.Failure("network")
        with self.assertRaises(r.Failure):
            self.tick()
        self.job = r.Job(self.root,self.path)
        self.meta.status.return_value = "PUBLISHED"
        self.meta.recent.return_value = [{"id":"m1","media_type":"IMAGE","caption":self.doc["caption"],
                                         "permalink":"https://www.instagram.com/p/abc/","timestamp":self.at.isoformat()}]
        self.tick()
        self.assertEqual("m1",self.job.state["media_id"])
        self.meta.prepare.assert_called_once()
        self.meta.publish.assert_called_once()

    def test_lost_checkpoint_ack_can_retry_only_same_container(self):
        self.meta.publish.side_effect = r.Failure("connection")
        with self.assertRaises(r.Failure):
            self.tick()
        self.meta.publish.side_effect = None
        self.meta.publish.return_value = "m1"
        with patch.object(r, "now",return_value=self.at+timedelta(minutes=11)):
            self.tick(self.at+timedelta(minutes=11))
        self.assertEqual(["c1","c1"],[call.args[0] for call in self.meta.publish.call_args_list])
        self.meta.prepare.assert_called_once()

    def test_edited_caption_needs_fresh_approval_and_manual_never_calls_meta(self):
        edit = {"by":"ed","at":"2026-12-06T11:50:00Z","caption":"Changed"}
        self.maps["edits"][self.job.key] = edit
        self.tick()
        self.meta.prepare.assert_not_called()
        self.dec["cloud_edit_at"] = edit["at"]
        self.accounts.clear()
        self.tick()
        self.meta.publish.assert_not_called()

    def test_expired_ad_reels_and_legacy_imports_cannot_enter_runner(self):
        for d in [dict(self.doc,kind="reel"), dict(self.doc,story=True), dict(self.doc,id="legacy"),
                  dict(self.doc,reel_deadline="2026-12-04T15:00"), dict(self.doc,requires_approval=False),
                  dict(self.doc,slides=["../story.mp4"])]:
            self.path.write_text(json.dumps(d))
            with self.assertRaises(ValueError):
                r.Job(self.root,self.path)

    def test_encrypted_supplement_publishes_atomically_and_is_idempotent(self):
        bare, clone = self.root/"bare.git", self.root/"clone"
        subprocess.run(["git","init","-q","--bare",str(bare)],check=True)
        subprocess.run(["git","init","-q",str(clone)],check=True)
        git(clone,"config","user.email","test@example.invalid")
        git(clone,"config","user.name","test")
        git(clone,"remote","add","origin",str(bare))
        radar = Radar(clone, b"x"*32)
        first = supplement(radar,[self.job],self.accounts)
        self.assertEqual(first,supplement(radar,[self.job],self.accounts))
        files = radar.files(first)
        self.assertEqual(["cards.enc"],sorted(x for x in files if x and "/" not in x))
        self.assertTrue(all(x.endswith(".enc") for x in files if x))
        data = json.loads(unseal(radar.blob(first,"cards.enc"),b"x"*32))
        self.assertEqual((self.job.key,False),(data["posts"][0]["key"],data["posts"][0]["manual"]))
        with self.assertRaises(ValueError):
            unseal(seal(b"sample",b"x"*32),b"y"*32)


if __name__ == "__main__":
    unittest.main()

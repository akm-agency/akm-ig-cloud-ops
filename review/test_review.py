import io
import json
import subprocess
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from review import cli
from review.inbox import LEDGER, ReviewInbox, git, merged_maps
import runner


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()/"private"
        self.job_path=self.root/"cloud_state/posts/account/cloud-test/publish.json"
        folder=self.job_path.parent
        (folder/"slides").mkdir(parents=True)
        (folder/"slides/01.jpg").write_bytes(b"\xff\xd8\xfftest\xff\xd9")
        doc={"id":"cloud-test","account":"account","caption":"Caption\nsecond line","score":8,
             "created_at":"2026-12-01T00:00:00Z","slides":["slides/01.jpg"],"status":"ready","requires_approval":True}
        self.job_path.write_text(json.dumps(doc))
        (folder/"critic.json").write_text('{"score":8,"raw_score":7.3}')
        self.job=cli.Job(self.root,self.job_path)
        self.key=self.job.key
        self.maps={"decisions":{},"edits":{},"slotcfg":{}}
        self.event={"by":"alice","at":"2026-12-05T09:00:00Z","review_run":"123"}
        self.at=datetime(2026,12,5,9,1,tzinfo=timezone.utc)
        self.args={"action":"approve","post_version":cli.mark(self.job,None),"slot_msk":"2026-12-05 12:10"}

    def submit(self, public=None, private=None, **options):
        return cli.submit([self.job],public or self.maps,private or {},{**self.args,**options},self.event,self.at)

    def test_index_and_version_bound_to_public_caption_edit(self):
        self.maps["edits"][self.key]={"at":"2026-12-05T08:30:00Z","by":"ted","caption":"Updated caption"}
        index=cli.render_index([self.job],self.maps,["account"])
        self.assertIn("Updated caption",index)
        self.assertIn("**7.3**",index)
        self.assertIn("slides/01.jpg",index)
        self.assertIn(self.job.version,index)
        with self.assertRaisesRegex(ValueError,"caption changed"):
            self.submit()
        ref=cli.mark(self.job,self.maps["edits"][self.key])
        ledger=self.submit(post_version=ref)
        self.assertEqual(ledger[self.key]["cloud_edit_at"],self.maps["edits"][self.key]["at"])
        self.assertEqual(cli.decision(self.job,merged_maps(self.maps,ledger))["status"],"approved")

    def test_refuses_past_slots_collisions_and_uploaded_posts(self):
        with self.assertRaises(ValueError):
            self.submit(slot_msk="2026-12-05 11:59")
        self.maps["decisions"]["account__cloud-other"]={"decision":"approved","slot":"2026-12-05 12:10"}
        with self.assertRaises(ValueError): self.submit()
        self.maps["decisions"]={self.key:{"decision":"uploaded","at":"2026-12-04T00:00:00Z"}}
        with self.assertRaisesRegex(ValueError,"recorded"): self.submit()

    def test_newer_public_revocation_and_equal_time_fail_closed(self):
        own=self.submit()
        web=deepcopy(self.maps)
        web["decisions"][self.key]={"decision":"unapprove","at":"2026-12-05T09:02:00Z"}
        self.assertEqual(cli.decision(self.job,merged_maps(web,own))["status"],"ready")
        web["decisions"][self.key]=dict(own[self.key],slot="2026-12-05 12:20")
        self.assertEqual(cli.decision(self.job,merged_maps(web,own))["status"],"ready")
        web["decisions"][self.key]={"decision":"unapprove","at":"invalid"}
        self.assertEqual(cli.decision(self.job,merged_maps(web,own))["status"],"ready")

    def test_human_dispatcher_and_timestamp_come_only_from_github(self):
        path=self.root/"event.json"
        path.write_text(json.dumps({"sender":{"id":5},"inputs":dict(self.args,by="imposter",at="forged")}))
        env={"GITHUB_REPOSITORY":cli.REPO,"GITHUB_REF":"refs/heads/main","GITHUB_EVENT_NAME":"workflow_dispatch",
             "GITHUB_EVENT_PATH":str(path),"GITHUB_RUN_ID":"123","GITHUB_RUN_ATTEMPT":"1","GITHUB_ACTOR":"alice","GITHUB_TOKEN":"test"}
        run={"id":123,"event":"workflow_dispatch","head_branch":"main","repository":{"full_name":cli.REPO},
             "run_attempt":1,"actor":{"id":5,"login":"alice","type":"User"},"created_at":self.event["at"]}
        with patch("urllib.request.urlopen",return_value=io.BytesIO(json.dumps(run).encode())):
            self.assertEqual(cli.authenticated_event(env)[1],self.event)
        for field,value in [("GITHUB_REF","refs/heads/test"),("GITHUB_RUN_ATTEMPT","2"),("GITHUB_ACTOR","other")]:
            with patch("urllib.request.urlopen",return_value=io.BytesIO(json.dumps(run).encode())),self.assertRaises(ValueError):
                cli.authenticated_event(dict(env,**{field:value}))

    def test_remote_private_revocation_after_durable_claim_prevents_meta_publish(self):
        remote=self.root.parent/"private.git"
        subprocess.run(["git","init","-q","--bare",str(remote)],check=True)
        git(self.root,"init","-q")
        git(self.root,"config","user.email","test@example.invalid")
        git(self.root,"config","user.name","test")
        git(self.root,"remote","add","origin",str(remote))
        ledger_path=self.root/LEDGER
        ledger_path.parent.mkdir(parents=True)
        ledger=self.submit()
        def commit(data):
            ledger_path.write_text(json.dumps(data))
            git(self.root,"add","--",LEDGER)
            git(self.root,"commit","-qm","test decision")
            git(self.root,"push","-q","origin","HEAD:main")
        commit(ledger)
        public=Mock()
        public.inbox.return_value=self.maps
        inbox=ReviewInbox(self.root,public)
        def checkpoint(root,path,state):
            if "attempt" in state:
                revoke=dict(ledger[self.key],decision="unapprove",at="2026-12-05T09:10:00Z")
                commit({self.key:revoke})
        due=datetime(2026,12,5,9,11,tzinfo=timezone.utc)
        with patch.object(runner,"Meta") as meta,patch.object(runner,"signed_slides",return_value=["https://example.invalid"]), \
             patch.object(runner,"now",return_value=due),patch.object(runner,"checkpoint",side_effect=checkpoint):
            meta.return_value.recent.return_value=[]
            meta.return_value.prepare.return_value="test-container"
            runner.tick_job(self.job,inbox,{"account":{}},due)
            meta.return_value.prepare.assert_called_once()
            meta.return_value.publish.assert_not_called()
        self.assertEqual(self.job.state["status"],"ready")
        self.assertGreaterEqual(public.inbox.call_count,3)


if __name__=="__main__":
    unittest.main()

"""Offline integration test for the deployed worker; all queue output is temporary."""
from argparse import Namespace
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from . import directed, editorial, generate, media, provider


def spec():
    labels=["One rare stone reveals the history of a frozen lake.",
            "A survey identified the first outcrop beside the abandoned road.",
            "The geologists measured three different bands in the exposed rock.",
            "An old aerial photograph preserves the outline of the former lake.",
            "Fine layers mark separate periods when the water was calm.",
            "The brown stripe corresponds to sediment carried by an ancient river.",
            "A surviving shoreline was still visible above the modern forest."]
    return {"research_id":0,"title":"A lake hidden in the rock layers","topic":"Test lake core survey, 1972",
            "caption":"A lake left evidence seldom seen from the forest floor.",
            "editorial_test":{"reference_url":"","primary_metric":"shares_per_1000",
                              "recipient":"Someone interested in the geology of lakes",
                              "payoff":"A sediment signature survives in the rocks"},
            "cards":[{"text":t,"fact_query":"historical survey "+t,"image_queries":["documented geological archive","a second field survey photo"]} for t in labels]}


def proof(i,text):
    return {"slide":i,"status":"supported","url":f"https://example.org/survey/{i}","quote":text,
            "reason":"Exact wording from the contemporaneous survey."}


def review(s):
    return {"parts":dict.fromkeys(editorial.WEIGHTS,8),"checks":dict.fromkeys(editorial.CHECKS,True),
            "blocking":[],"best":"The cover earns its payoff on card six.","worst":"Card three is technical.",
            "proofs":[proof(i,c["text"]) for i,c in enumerate(s["cards"])]}


def record(item):
    i,card=item
    return {"slide":i,"results":[{"url":f"https://example.org/survey/{i}","title":"Archive record","snippet":card.get("text",card["fact_query"])}]}


class SmokeModels:
    def __init__(self,fail=False):
        self.used=[]
        self.fail=fail

    def ask(self,stage,prompt,images=()):
        self.used.append({"stage":stage,"model":"test-fixture"})
        s=spec()
        if stage=="critic":
            assert len(images)==8
            for image in images:
                with Image.open(image) as im:
                    assert im.size==(1080,1350)
            result=review(s)
            if self.fail:
                result["parts"]["follow"]=6.99
            return result
        if stage=="picture_editor":
            assert len(images)==1
            return {"picks":[f"{n:02d}-00" for n in range(7)]}
        if stage=="research_editor":
            return {"pitches":[dict.fromkeys(("query","image_query","tension","payoff","cover_photo"),value) for value in
                                ("Contemporary lake deposit survey archive","Historic geological archive second survey")]}
        if stage=="writer":
            return s
        return {"cards":[c["text"] for c in s["cards"]],"caption":s["caption"]}


def images(item,directory):
    i,card=item
    # Synthetic fixture only, never used in the production search path.
    rng=random.Random(i+100)
    pixels=bytes(rng.randint(0,255) for _ in range(15*15*3))
    im=Image.frombytes("RGB",(15,15),pixels).resize((800,760),Image.Resampling.BILINEAR)
    path=directory/f"{i:02d}-00.jpg"
    im.save(path)
    return [{"id":path.stem,"title":card["text"],"url":f"https://example.org/img/{i}",
             "page":"https://example.org/archive","hash":media.fingerprint(im),"path":path}]


class CloudEditorTests(unittest.TestCase):
    def test_render_verify_admit_and_reject(self):
        channel={"floor":7,"face":{},"formula":{},"examples":{},"playbook":"","display_name":"Survey archive"}
        with TemporaryDirectory() as temp, patch.object(media,"source_evidence",record), patch.object(media,"pitch_evidence",return_value={"slide":0,"available_photo_subjects":[{}]}), patch.object(media,"photo_candidates",images):
            root=Path(temp)
            with self.assertRaisesRegex(provider.Rejected,"Copy revision|Visual QA declined"):
                generate.assemble(root,"rocksfalls",channel,SmokeModels(True),[],{})
            self.assertEqual(list(root.rglob("publish.json")),[])
            slug=generate.assemble(root,"rocksfalls",channel,SmokeModels(),[],{})
            folder=root/"cloud_state/posts/rocksfalls"/slug
            p=provider.read(folder/"publish.json",{})
            self.assertTrue(p["requires_approval"])
            self.assertEqual((p["score"],p["status"],p["id"]),(8,"ready",slug))
            self.assertEqual(p["slide_sha256"],[sha256((folder/n).read_bytes()).hexdigest() for n in p["slides"]])
            self.assertEqual(provider.read(folder/"critic.json",{})["review_stage"],"finished_carousel")
            self.assertEqual(len(generate.inventory(root,"rocksfalls")),1)
            provider.save(folder/"delivery.json",{"status":"published"})
            self.assertEqual(generate.inventory(root,"rocksfalls")[0]["status"],"published")

    def test_failed_proof_or_failed_follow_blocks(self):
        s=spec()
        data=[record(row) for row in enumerate(s["cards"])]
        v=review(s)
        self.assertEqual(editorial.grade(v,data,7),8)
        for change in ("follow","spread","quote","frame","bool","fictional","cover","score"):
            bad=deepcopy(v)
            if change in ("follow","spread"):
                bad["parts"][change]=6.99
            elif change=="quote":
                bad["proofs"][1]["quote"]="a fake quotation presumably presented in the source"
            elif change=="frame":
                bad["checks"]["images_match"]=False
            elif change=="bool":
                bad["parts"]["stop"]=True
            elif change=="fictional":
                bad["proofs"][3]["status"]="fictional"
            elif change=="cover":
                bad["proofs"].pop(0)
            elif change=="score":
                bad["parts"].update(stop=1,fit=1)
            with self.subTest(case=change), self.assertRaises(provider.Rejected):
                editorial.grade(bad,data,7)

    def test_single_revision_requires_a_new_visual_pass(self):
        class CopyRevision(SmokeModels):
            def __init__(self):
                super().__init__()
                self.checks=0
            def ask(self,stage,prompt,images=()):
                if stage=="revision":
                    assert len(images)==len(spec()["cards"])
                    assert provider.schema(stage,len(images))["properties"]["cards"]["maxItems"]==len(images)
                    self.used.append({"stage":stage,"model":"revision-fixture"})
                    lines=[c["text"] for c in spec()["cards"]]
                    lines[0]="A rare stone preserved the history of the frozen lake."
                    return {"cards":lines,"caption":spec()["caption"]}
                result=super().ask(stage,prompt,images)
                if stage=="critic":
                    self.checks+=1
                    if self.checks==1:
                        result["parts"]["spread"]=6
                return result
        channel={"floor":7,"face":{},"formula":{},"examples":{},"playbook":"","display_name":"Survey archive"}
        with TemporaryDirectory() as tmp, patch.object(media,"source_evidence",record), patch.object(media,"pitch_evidence",return_value={"slide":0,"available_photo_subjects":[{}]}), patch.object(media,"photo_candidates",images):
            root=Path(tmp)
            model=CopyRevision()
            slug=generate.assemble(root,"rocksfalls",channel,model,[],{})
            folder=root/"cloud_state/posts/rocksfalls"/slug
            self.assertEqual(model.checks,2)
            self.assertIn("preserved",provider.read(folder/"publish.json",{})["title"])
            self.assertFalse((folder/"photos").exists())
            self.assertFalse((root/"cloud_state/editor/pending/rocksfalls").exists())

    def test_critic_selects_only_verbatim_passage_from_same_card(self):
        s=spec()
        data=[record(row) for row in enumerate(s["cards"])]
        v=review(s)
        for p in v["proofs"]:
            p.pop("quote")
            p.pop("url")
            p["evidence_id"]=f"{p['slide']}.0.0"
        self.assertEqual(editorial.grade(editorial.bind_proofs(v,data),data,7),8)
        v["proofs"][1]["evidence_id"]="0.0.0"
        with self.assertRaises(provider.Rejected):
            editorial.grade(editorial.bind_proofs(v,data),data,7)

    def test_missing_photo_searches_alternate_for_that_card_only(self):
        from unittest.mock import Mock
        rows=[[{"id":"00-00","url":"u0","hash":0}],[{"id":"01-00","url":"u1","hash":1<<62}]]
        other={"id":"01-20","url":"u2","hash":(1<<64)-1}
        model=Mock()
        model.ask.side_effect=[{"picks":["00-00",None]},{"searches":[{"slide":1,"query":"New archive photograph"}]},
                               {"picks":["00-00","01-20"]}]
        cards=[{"text":"One cover"},{"text":"Next card"}]
        with TemporaryDirectory() as tmp, patch.object(media,"photo_candidates",return_value=[other]) as retry, \
                patch.object(media,"contact"),patch.object(editorial,"pick_prompt",return_value="inspect"):
            chosen=generate.choose_photos(cards,rows,Path(tmp),model)
        self.assertEqual([r["id"] for r in chosen],["00-00","01-20"])
        self.assertEqual(retry.call_args.args[0][0],1)
        self.assertIn("New archive photograph",retry.call_args.args[0][1]["image_queries"])
        self.assertTrue(retry.call_args.kwargs["alternate"])

    def test_provider_clock_survives_runs_and_clears_on_recovery(self):
        with TemporaryDirectory() as tmp, patch.object(provider.Models,"gemini",side_effect=provider.Unavailable("HTTP 429")), \
                patch.object(provider.Models,"fallback",return_value=("reserve",'{"ok":true}')) as reserve:
            d=Path(tmp)
            for t in (1000,2799):
                with patch.object(provider.time,"time",return_value=t),self.assertRaises(provider.Unavailable):
                    provider.Models(d).ask("writer","")
            reserve.assert_not_called()
            with patch.object(provider.time,"time",return_value=2800):
                self.assertTrue(provider.Models(d).ask("writer","")["ok"])
            with patch.object(provider.Models,"gemini",return_value=("gemini",'{"ok":true}')):
                self.assertTrue(provider.Models(d).ask("critic","")["ok"])
            self.assertNotIn("unavailable_since",provider.read(d/"gemini_health.json",{}))
            reserve.assert_called_once()

    def test_unavailable_visual_reviewer_resumes_same_images(self):
        channel={"floor":7,"face":{},"formula":{},"examples":{},"playbook":"","display_name":"Survey archive"}
        class Outage(SmokeModels):
            def ask(self,stage,prompt,images=()):
                if stage=="critic":
                    raise provider.Unavailable("transient vision failure")
                return super().ask(stage,prompt,images)
        with TemporaryDirectory() as tmp, patch.object(media,"source_evidence",record), patch.object(media,"pitch_evidence",return_value={"slide":0,"available_photo_subjects":[{}]}), patch.object(media,"photo_candidates",images):
            root=Path(tmp)
            with self.assertRaises(provider.Unavailable):
                generate.assemble(root,"rocksfalls",channel,Outage(),[],{})
            self.assertFalse(list(root.rglob("publish.json")))
            pending=root/"cloud_state/editor/pending/rocksfalls"
            self.assertTrue((pending/"editorial.json").is_file())
            initial=provider.read(pending/"editorial.json",{})["slide_sha256"]
            model=SmokeModels()
            slug=generate.assemble(root,"rocksfalls",channel,model,[],{})
            self.assertEqual([r["stage"] for r in model.used],["critic"])
            self.assertFalse(pending.exists())
            self.assertEqual(initial,provider.read(root/"cloud_state/posts/rocksfalls"/slug/"publish.json",{})["slide_sha256"])

    def test_no_fallback_to_evade_content_rejection(self):
        with TemporaryDirectory() as tmp, patch.object(provider.Models,"gemini",side_effect=provider.Rejected("incomplete")), \
                patch.object(provider.Models,"fallback") as fallback:
            provider.save(Path(tmp)/"gemini_health.json",{"unavailable_since":1})
            with self.assertRaises(provider.Rejected):
                provider.Models(Path(tmp)).ask("writer","")
            fallback.assert_not_called()

    def test_rotation_stock_repetition_and_duplicates(self):
        cfg={"a":{},"b":{}}
        queue={"a":[],"b":[]}
        self.assertEqual(generate.choose(cfg,queue,{"last_attempt":{"a":5}},10),"b")
        for k in queue:
            queue[k]=[{"status":"ready"}]*10
        self.assertIsNone(generate.choose(cfg,queue,{},10))
        self.assertTrue(editorial.duplicate("The Lake's Hidden Core!",["The Lakes Hidden Core"]))
        self.assertTrue(editorial.same_event("A 1925 Gros Ventre landslide in Wyoming",
                                             ["The dam gave way | gros ventre kelly flood"]))
        row={"id":"x","url":"https://example.org/x","hash":145}
        with self.assertRaisesRegex(provider.Rejected,"Duplicate photo"):
            generate.selected([[row],[row]],{"picks":["x","x"]})

    def test_measured_reference_index_binds_exact_channel_url(self):
        story=spec()
        story["editorial_test"].pop("reference_url")
        story["editorial_test"]["reference_id"]=1
        result=editorial.validate(story,["https://www.instagram.com/p/study/"],[])
        self.assertEqual(result["editorial_test"]["reference_url"],"https://www.instagram.com/p/study/")
        result["editorial_test"].pop("reference_url")
        result["editorial_test"]["reference_id"]=99
        with self.assertRaises(provider.Rejected):
            editorial.validate(result,["https://www.instagram.com/p/study/"],[])

    def test_pitch_uses_actions_from_the_same_account_not_likes(self):
        channel={"examples":{"recent_tests":[
            {"link":"a","headline":"Thin ice","reach":2000,"shares":10,"follows":2},
            {"link":"b","headline":"Broad curiosity","reach":500,"shares":0,"follows":0,"likes":99999},
            {"link":"c","headline":"Hidden fault","reach":100,"shares":9,"follows":3}]}}
        rows=editorial.measured_winners(channel)
        self.assertEqual([r["url"] for r in rows],["c","a"])
        self.assertEqual(rows[0]["follows_per_1000"],30)

    def test_directed_brief_is_reserved_exactly_once_under_normal_stock_limit(self):
        brief={"id":"archival-test","account":"rocksfalls","expires_at":"2026-12-07T00:00:00+00:00"}
        channels={"rocksfalls":{}}
        stocks={"rocksfalls":[]}
        current="2026-12-04T23:00:00+00:00"
        self.assertTrue(directed.can_assign(brief,{},channels,stocks,10,current))
        self.assertFalse(directed.can_assign(brief,{"directed_attempts":{"archival-test":current}},channels,stocks,10,current))
        self.assertFalse(directed.can_assign(brief,{},channels,{"rocksfalls":[{"status":"ready"}]},1,current))
        self.assertFalse(directed.can_assign(brief,{},channels,stocks,10,"2026-12-08T00:00:00+00:00"))
        reserved={"directed_attempts":{"archival-test":current},"attempts":[{"pilot_id":"archival-test",
                  "reason":"Writer did not identify the researched story"}]}
        self.assertTrue(directed.can_assign(brief,reserved,channels,stocks,10,current))
        reserved["attempts"].append({"pilot_id":"archival-test","technical_recovery":True})
        self.assertFalse(directed.can_assign(brief,reserved,channels,stocks,10,current))

    def test_measured_feedback_only_for_identified_like_for_like_posts(self):
        channel={"examples":{"historical_examples":[],"recent_tests":[]}}
        posts=[{"title":"A lake left a clue in the rock","permalink":"https://www.instagram.com/p/abcdef/"}]
        measured={"code":"abcdef","account":"rocksfalls","format":"CAROUSEL_ALBUM","product":"FEED",
                  "age_hours":24.3,"shares":11,"follows":None,"benchmarks":{"shares_per_1000":{"n":8,"value":3.1}}}
        rows=[measured,dict(measured,account="other"),dict(measured,code="unknown"),dict(measured,format="VIDEO")]
        ctx=generate.current_context(channel,"rocksfalls",posts,rows)["examples"]["cloud_measured_24_72_hours"]
        self.assertEqual(len(ctx),1)
        self.assertIsNone(ctx[0]["follows"])
        self.assertEqual(ctx[0]["benchmarks"]["shares_per_1000"]["n"],8)


if __name__=="__main__":
    unittest.main()

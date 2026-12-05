"""Verify a December 5 editor admission against the exact rendered assets and current IG history."""
import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

ROOT=Path.cwd().resolve()
sys.path.insert(0,str(ROOT/"publisher"))
sys.path.insert(0,str(ROOT))
from meta import Meta
from runner import Job
from transport import Radar,get_key
from review.cli import mark
from review.inbox import ReviewInbox

MSK=timezone(timedelta(hours=3))
DATE="2026-12-05"
PUBLIC="https://github.com/akm-agency/akm-ig-radar.git"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def instant(value):
    return datetime.fromisoformat(value.replace("Z","+00:00"))


def review(job,ticket,maps):
    d=job.doc
    artifact=read(job.folder/"editorial.json")
    c=read(job.folder/"critic.json")
    stamp=sha256(json.dumps([d["caption"],d["slides"],job.hashes],ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
    sources={p["url"] for p in c["proofs"] if p.get("status")=="supported" and p.get("quote") and p.get("reason") and p.get("url")}
    parts=c.get("parts",{})
    checks=[ticket.get("account")==d["account"],ticket.get("slug")==d["id"],ticket.get("edition")==DATE,
            ticket.get("approval_status")=="required",ticket.get("fact_verified") is True,
            ticket.get("caption_sha256")==sha256(d["caption"].encode()).hexdigest(),ticket.get("slide_sha256")==job.hashes,
            ticket.get("content_sha256")==c.get("content_sha256")==stamp,artifact.get("slide_sha256")==job.hashes,
            bool(ticket.get("fact_model")),bool(ticket.get("critic_model")),c.get("verdict")=="ready",
            c.get("review_stage")=="finished_carousel",not c.get("blocking"),bool(c.get("checks")),all(v is True for v in c.get("checks",{}).values()),
            ticket.get("score")==c.get("score")==d["score"],ticket.get("parts")==parts,
            min(d["score"],parts.get("follow",0),parts.get("spread",0))>=7, bool(sources),sources==set(ticket.get("sources",[])),
            all(urlsplit(url).scheme=="https" and urlsplit(url).netloc for url in sources),
            len(c["proofs"])==len(d["slides"])-1,len(artifact["photos"])==len(d["slides"])-1,
            len(set(d["slide_sha256"]))==len(d["slides"])]
    if not all(checks):raise ValueError("Admission or frozen artifacts disagree")
    if maps["decisions"].get(job.key) or maps["edits"].get(job.key) or job.state.get("attempt") or job.state.get("media_id"):
        raise ValueError("Already has a decision, caption edit, attempt, or publication")
    return mark(job,None)


def words(value):
    return re.findall(r"[a-z0-9]+",(value or "").casefold())


def evaluate(job,rows,all_jobs,maps):
    cap=words(job.doc["caption"]); sig=" ".join(cap)
    terms=set(words(job.doc["title"]+" "+job.doc.get("topic","")))-set("the and are was were has had did for who from this that with about over they their into what why never after how its not you yes one six today only most things which".split())
    likely=[]
    count=0
    for row in rows:
        if row.get("media_type") not in {"CAROUSEL_ALBUM","IMAGE","VIDEO"}:continue
        if row.get("media_type")=="CAROUSEL_ALBUM" and instant(row["timestamp"]).astimezone(MSK).date().isoformat()==DATE:count+=1
        txt=words(row.get("caption"))
        if sig==" ".join(txt):raise ValueError("Exact caption already in Instagram: "+row["permalink"])
        overlap=terms.intersection(txt)
        ngrams=lambda x:{tuple(x[i:i+5]) for i in range(len(x)-4)}
        if len(ngrams(cap)&ngrams(txt))>=3 or len(overlap)>=3 and len(overlap)>=.35*len(terms):
            likely.append((row["permalink"],sorted(overlap),row.get("caption","")[:320]))
    reserved=0
    for other in all_jobs:
        if other.doc["account"]!=job.doc["account"] or other.state.get("media_id") or other.state.get("status")=="published":continue
        action=maps["decisions"].get(other.key) or {}
        if action.get("decision")=="approved" and str(action.get("slot","")).startswith(DATE):reserved+=1
    if count+reserved>=2:raise ValueError(f"Two slots already accounted for (live {count}, reserved {reserved})")
    return count,reserved,likely


def recent(meta):
    cutoff=datetime.now(timezone.utc)-timedelta(days=30)
    after=None; rows=[]
    while True:
        args={"limit":100,"fields":"id,timestamp,permalink,media_type,media_product_type,caption"}
        if after:args["after"]=after
        result=meta.get(meta.user+"/media",**args)
        for item in result["data"]:
            if instant(item["timestamp"])<cutoff:return rows
            rows.append(item)
        page=result.get("paging") or {}
        if not page.get("next"):return rows
        nxt=(page.get("cursors") or {}).get("after")
        if not nxt or nxt==after:raise ValueError("Incomplete live feed pagination")
        after=nxt


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--account",default="")
    args=parser.parse_args()
    if datetime.now(MSK).date().isoformat()!=DATE:raise ValueError("This review applies only on December 5 Moscow time")
    accounts={r["username"].lower():r for r in json.loads(os.environ["META_ACCOUNTS_JSON"])}
    jobs=[Job(ROOT,p) for p in (ROOT/"cloud_state/posts").glob("*/cloud-*/publish.json")]
    lookup={j.key:j for j in jobs}; feeds={}
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["git","init","-q",tmp],check=True)
        subprocess.run(["git","-C",tmp,"remote","add","origin",PUBLIC],check=True)
        maps=ReviewInbox(ROOT,Radar(Path(tmp),get_key())).inbox()
    tickets=sorted((ROOT/"cloud_state/dec05_editor/admitted").glob("*.json"))
    print("Admission tickets",len(tickets))
    for file in tickets:
        if args.account and not file.stem.startswith(args.account+"__"):continue
        ticket=read(file); job=lookup.get(file.stem)
        if not job:print(file.stem,"HOLD: no matching publisher manifest");continue
        try:
            ref=review(job,ticket,maps)
            acc=job.doc["account"]
            if acc not in accounts:print(job.key,"MANUAL: no publishing assignment");continue
            if acc not in feeds:
                meta=Meta(accounts[acc]);meta.verify_account();feeds[acc]=recent(meta)
            count,reserved,flags=evaluate(job,feeds[acc],jobs,maps)
            print(json.dumps({"job":job.key,"code":ref,"today_live":count,"already_reserved":reserved,
                "potential_topic_matches":flags,"title":job.doc["title"],"topic":job.doc.get("topic"),
                "sources":ticket["sources"],"score":ticket["score"],"parts":ticket["parts"],
                "status":"operator_review_required"},ensure_ascii=False))
        except (ValueError,TypeError,KeyError) as exc:print(job.key,"HOLD",str(exc))

if __name__=="__main__":main()

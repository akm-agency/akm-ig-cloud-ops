"""Private queue and manual GitHub decisions. No Instagram requests."""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .inbox import LEDGER, git, instant, merged_maps

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"publisher"))
from runner import Job, MSK, decision, slot_collision
from transport import Radar, get_key

REPO="akm-agency/akm-ig-cloud-ops"
WEB="https://github.com/"+REPO
PUBLIC="https://github.com/akm-agency/akm-ig-radar.git"
INDEX="review/index.md"
ACTIONS={"approve":"approved","reject":"reject","rework":"rework","unapprove":"unapprove"}


def mark(job, edit):
    caption=(edit or {}).get("caption") or job.doc["caption"]
    stamp=json.dumps([caption,(edit or {}).get("at")],ensure_ascii=False,separators=(",",":"))
    return job.key+"@"+job.version+"."+hashlib.sha256(stamp.encode()).hexdigest()[:24]


def safe_title(value):
    text=" ".join(str(value).split()).replace("<","&lt;").replace(">","&gt;")
    return re.sub(r"([\\\[\]*_\x60#|])",r"\\\1",text)


def render_index(jobs,maps,api_names):
    lines=["# Карусели на проверку","",
           "[Открыть форму решения в GitHub Actions]("+WEB+"/actions/workflows/review.yml)","",
           "На телефоне откройте форму в браузере, нажмите **Run workflow**, выберите ветку **main** и действие. Скопируйте код версии из карточки. Для одобрения укажите будущий слот в формате **ГГГГ-ММ-ДД ЧЧ:ММ** по Москве (UTC+3).","",
           "Для снятия со слота выберите **unapprove**, для возврата автору — **rework**, для отклонения — **reject**. Публикация в Instagram возможна на подключённых API-аккаунтах после дополнительных проверок издателя.",""]
    for heading,status in [("Ожидают решения","ready"),("Одобрены","approved")]:
        lines+=["## "+heading,""]
        count=0
        for job in sorted(jobs,key=lambda j:(j.doc["account"],j.doc["created_at"],j.key)):
            desired=decision(job,maps)
            if job.state.get("status")=="published" or job.state.get("attempt") or desired["status"]!=status:
                continue
            count+=1
            name=job.doc["account"]
            critic_file=job.folder/"critic.json"
            critic=json.loads(critic_file.read_text(encoding="utf-8")) if critic_file.exists() else {}
            raw=next((critic[k] for k in ("raw_score","raw","score") if type(critic.get(k)) in (int,float)),job.doc["score"])
            base="../"+job.folder.relative_to(job.root).as_posix()+"/"
            links=["["+str(i)+"]("+base+slide+")" for i,slide in enumerate(job.doc["slides"],1)]
            caption=desired["caption"]
            title=job.doc.get("title") or job.doc.get("cover") or caption.splitlines()[0]
            route="API" if name in api_names else "ручная публикация"
            slot=" · "+desired["slot"]+" МСК" if status=="approved" and desired.get("slot") else ""
            lines+=["### @"+name+" · "+safe_title(title),"",
                    "Исходный балл критика **"+str(raw)+"** · балл очереди **"+str(job.doc["score"])+"** · "+route+slot,"",
                    "[Обложка]("+base+job.doc["slides"][0]+") · Кадры в порядке публикации "+" · ".join(links),"",
                    "**Подпись**","",*["    "+line for line in caption.splitlines()], "",
                    "**Код версии для формы решения**","","    "+mark(job,maps["edits"].get(job.key)), ""]
        if not count: lines+=["Пока пусто.",""]
    return "\n".join(lines).rstrip()+"\n"


def authenticated_event(env):
    if env.get("GITHUB_REPOSITORY")!=REPO or env.get("GITHUB_REF")!="refs/heads/main":
        raise ValueError("Review requires the private repository main branch")
    event=json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    if env["GITHUB_EVENT_NAME"]!="workflow_dispatch": raise ValueError("Unexpected event")
    args=event.get("inputs") or {}
    rid=env["GITHUB_RUN_ID"]
    if not rid.isdecimal() or env.get("GITHUB_RUN_ATTEMPT")!="1":
        raise ValueError("Submit a decision as a new manual dispatch")
    url="https://api.github.com/repos/"+REPO+"/actions/runs/"+rid
    req=urllib.request.Request(url,headers={"Authorization":"Bearer "+env["GITHUB_TOKEN"],"Accept":"application/vnd.github+json"})
    with urllib.request.urlopen(req,timeout=20) as reply:
        run=json.load(reply)
    actor=run["actor"]
    if (str(run.get("id"))!=rid or run.get("event")!="workflow_dispatch" or run.get("head_branch")!="main"
            or run.get("repository",{}).get("full_name")!=REPO or run.get("run_attempt")!=1
            or actor.get("type")!="User" or actor.get("login")!=env.get("GITHUB_ACTOR")
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}",actor.get("login") or "")
            or event.get("sender",{}).get("id")!=actor.get("id")):
        raise ValueError("A decision requires the authenticated human GitHub dispatcher")
    instant(run["created_at"])
    if args.get("action","refresh")=="refresh":
        return args,None
    return args,{"by":actor["login"],"at":run["created_at"],"review_run":rid}


def submit(jobs,public,private,args,event,now):
    action=ACTIONS.get(args.get("action"))
    ref=args.get("post_version","").strip()
    if not action or len(ref)>260:
        raise ValueError("Choose a current review action and version")
    key=ref.partition("@")[0]
    job=next((j for j in jobs if j.key==key),None)
    edit=public["edits"].get(key)
    if not job or mark(job,edit)!=ref:
        raise ValueError("Version or caption changed; reopen the current review index")
    if job.state.get("status")=="published": raise ValueError("Already published")
    maps=merged_maps(public,private)
    if decision(job,maps)["status"]=="published":
        raise ValueError("Another editor has already recorded the publication")
    previous=maps["decisions"].get(key)
    if previous:
        before=instant(previous["at"])
        submitted=instant(event["at"])
        if before>submitted or before==submitted and action=="approved":
            raise ValueError("There is a newer or simultaneous decision; reopen the index")
    remark=args.get("comment") or ""
    if not isinstance(remark,str) or len(remark)>1000: raise ValueError("Comment limit is 1000 characters")
    d={**event,"decision":action,"comment":remark,"cloud_version":job.version}
    if action=="approved":
        slot=args.get("slot_msk") or ""
        if not re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d",slot):
            raise ValueError("Set a future Moscow slot YYYY-MM-DD HH:MM")
        scheduled=datetime.strptime(slot,"%Y-%m-%d %H:%M").replace(tzinfo=MSK)
        if (job.state.get("attempt") or scheduled<=max(instant(event["at"]),now)
                or slot_collision(job,slot,maps)):
            raise ValueError("Slot occupied, past, or delivery in progress")
        d.update(slot=slot,cloud_edit_at=(edit or {}).get("at"))
        projected=merged_maps(public,{**private,key:d})
        if decision(job,projected)["status"]!="approved":
            raise ValueError("Publisher cannot accept approval for the current caption")
    return {**private,key:d}


def main():
    if sys.argv[1:]==["--refresh-production"]:
        args,event={"action":"refresh"},None
    elif not sys.argv[1:]:
        args,event=authenticated_event(os.environ)
    else:
        raise ValueError("Unknown mode")
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["git","init","-q",tmp],check=True)
        git(tmp,"remote","add","origin",PUBLIC)
        public_radar=Radar(Path(tmp).resolve(),get_key())
        for attempt in range(5):
            git(ROOT,"fetch","--no-tags","--depth=1","origin","refs/heads/main")
            git(ROOT,"checkout","--quiet","--detach","FETCH_HEAD")
            jobs=[Job(ROOT,p) for p in (ROOT/"cloud_state/posts").glob("*/cloud-*/publish.json")]
            public=public_radar.inbox()
            ledger=ROOT/LEDGER
            private=json.loads(ledger.read_text(encoding="utf-8")) if ledger.is_file() else {}
            targets=[INDEX]
            if event is not None:
                private=submit(jobs,public,private,args,event,datetime.now(timezone.utc))
                ledger.parent.mkdir(parents=True,exist_ok=True)
                ledger.write_text(json.dumps(private,ensure_ascii=False,indent=2,sort_keys=True)+"\n",encoding="utf-8")
                targets.append(LEDGER)
            api_names=json.loads((ROOT/"publisher/daily_limits.json").read_text(encoding="utf-8"))
            post_tree=git(ROOT,"rev-parse","HEAD:cloud_state/posts").decode().strip()
            content=render_index(jobs,merged_maps(public,private),api_names)
            (ROOT/INDEX).write_text(content+"\n<!-- posts-tree "+post_tree+" -->\n",encoding="utf-8")
            git(ROOT,"add","--",*targets)
            if not git(ROOT,"diff","--cached","--quiet",output=False):
                print("Review index current"); return
            git(ROOT,"commit","-qm","Обновление приватного редакторского пульта")
            if not git(ROOT,"push","-q","origin","HEAD:refs/heads/main",output=False):
                print("Review saved on private main"); return
            time.sleep(2+attempt)
        raise RuntimeError("Private main changed repeatedly; review was not saved")


if __name__=="__main__":
    main()

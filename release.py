"""Run one due advertising wave. The private ledger is updated before publishing."""
import base64
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import sys
import time
import unicodedata
import uuid
from urllib.parse import urlsplit

import requests

HERE = Path(__file__).resolve().parent
REPO = "akm-agency/akm-ig-cloud-ops"
GH = f"https://api.github.com/repos/{REPO}"
STATE_BRANCH = "ad-state-20261205"
REF = f"{GH}/contents/ledger.json"
IDS = [590739,590740,590741,590742,590743,590744,590757,590758]
CAIRO = timezone(timedelta(hours=2))
META = "https://graph.facebook.com/v21.0/"
FIELDS = "id,username,caption,timestamp,permalink,media_product_type"
RATE_CODES = {4,17,32,613,80001,80002,80004}
def now():
    return datetime.now(CAIRO)
def stamp():
    return now().isoformat(timespec="seconds")
def norm(s):
    return " ".join(re.findall(r"\w+",unicodedata.normalize("NFKC", s or "").casefold()))
def config():
    if "GITHUB_ACTIONS" in os.environ:
        return os.environ["GITHUB_TOKEN"],json.loads(os.environ["META_ACCOUNTS_JSON"])
    root=HERE.parents[2]
    sys.path[:0]=[str(root/"work/cloud_ig"),str(root)]
    import graph
    import provision
    settings=json.loads((root/"config.json").read_text(encoding="utf-8"))["accounts"]
    return provision.session().headers["Authorization"].split()[1], [a for a in graph.accounts() if settings[a["username"].lower()]["enabled"] and not settings[a["username"].lower()].get("manual")]

def github(method,path,token,**kwargs):
    res=requests.request(method,path,headers={"Authorization":"Bearer "+token,"Accept":"application/vnd.github+json"},timeout=35,**kwargs)
    if res.status_code not in {200,201}:
        raise RuntimeError(f"GitHub {method} {res.status_code}")
    return res.json()

class Ledger:
    def __init__(self,token):
        self.token=token
        doc=github("GET",REF,token,params={"ref":STATE_BRANCH})
        self.sha=doc["sha"]
        self.data=json.loads(base64.b64decode(doc["content"]))
    def checkpoint(self,stage):
        self.data["updated_cairo"]=stamp()
        payload=json.dumps(self.data,ensure_ascii=False,indent=2).encode()
        result=github("PUT",REF,self.token,json={"message":"Reels 5 декабря • "+stage,"branch":STATE_BRANCH,"sha":self.sha,"content":base64.b64encode(payload).decode()})
        self.sha=result["content"]["sha"]

class MetaError(RuntimeError):
    def __init__(self,code,sub=None,retry_after=900):
        self.code=code
        self.sub=sub
        self.retry_after=retry_after
        super().__init__(f"Meta {code}/{sub}")

def meta(a,method,path,params):
    kwargs={"params" if method=="GET" else "data":params}
    try:
        res=requests.request(method,META+str(path),headers={"Authorization":"Bearer "+a["token"]},timeout=40,**kwargs)
        doc=res.json()
    except (requests.RequestException,ValueError):
        raise MetaError("network") from None
    if not res.ok or "error" in doc:
        err=doc.get("error",{})
        retry_after=900
        try:
            retry_after=max(retry_after,int(res.headers.get("Retry-After","0")))
            usage=json.loads(res.headers.get("x-business-use-case-usage","{}"))
            retry_after=max([retry_after]+[60*int(p.get("estimated_time_to_regain_access",0)) for rows in usage.values() for p in rows])
        except (ValueError,TypeError,AttributeError):pass
        raise MetaError(err.get("code",res.status_code),err.get("error_subcode"),retry_after)
    return doc

def feeds(a):
    rows=[]
    params={"fields":FIELDS,"limit":100,"since":int(datetime(2026,12,2,18,tzinfo=timezone.utc).timestamp())}
    while True:
        doc=meta(a,"GET",a["ig_id"]+"/media",params)
        rows.extend(doc["data"])
        if not doc.get("paging",{}).get("next"): return rows
        cursor=doc["paging"]["cursors"]["after"]
        if params.get("after")==cursor:raise RuntimeError("Incomplete feed")
        params["after"]=cursor

def evidence(name,r,p):
    link=p.get("permalink","")
    return bool(p.get("id") and p.get("username","").lower()==name and p.get("media_product_type")=="REELS" and
                re.fullmatch(r"https://(?:www\.)?instagram\.com/(?:reel|p)/[a-zA-Z0-9_-]+/?",link) and
                norm(r["caption"])[:120] in norm(p.get("caption")))
def confirm(rec,p):
    rec.update(status="confirmed",media_id=p["id"],permalink=p["permalink"],published_at=p["timestamp"],verified_cairo=stamp())
    rec.pop("error",None)

def asset(token,revision,r):
    try:
        doc=github("GET",f"{GH}/contents/{r['file']}",token,params={"ref":revision})
    except RuntimeError:
        ready_ref="ad-verified-20261205-"+str(r["message"])
        try:
            doc=github("GET",f"{GH}/contents/{r['file']}",token,params={"ref":ready_ref})
        except RuntimeError:
            if not os.environ.get("GITHUB_ACTIONS"):raise
            parts=github("GET",GH+"/git/trees/ad-parts-20261205-"+str(r["message"]),token)["tree"]
            def part(p):
                return base64.b64decode(github("GET",GH+"/git/blobs/"+p["sha"],token)["content"])
            with ThreadPoolExecutor(max_workers=4) as pool:
                raw=b"".join(pool.map(part,sorted(parts,key=lambda p:p["path"])))
            blob=hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw).hexdigest()
            if blob!=r["compact_blob"]:raise RuntimeError("Assembled source hash differs")
            assert github("POST",GH+"/git/blobs",token,json={"encoding":"base64","content":base64.b64encode(raw).decode()})["sha"]==blob
            tree=github("POST",GH+"/git/trees",token,json={"tree":[{"type":"blob","mode":"100644","path":r["file"],"sha":blob}]})["sha"]
            commit=github("POST",GH+"/git/commits",token,json={"tree":tree,"message":"Рекламный ролик "+str(r["message"]),"parents":[]})["sha"]
            try:github("POST",GH+"/git/refs",token,json={"ref":"refs/heads/"+ready_ref,"sha":commit})
            except RuntimeError:pass
            doc=github("GET",f"{GH}/contents/{r['file']}",token,params={"ref":ready_ref})
    url=doc["download_url"]
    if (not url.startswith(f"https://raw.githubusercontent.com/{REPO}/") or "?" not in url or
        not doc["size"] or doc["name"]!=r["file"] or doc["sha"] not in {r["git_blob"],r.get("compact_blob")}):
        raise RuntimeError("Missing signed source")
    return url

def checked_meta_source(a,r):
    evidence_path=HERE/"reference_checks.json"
    if not evidence_path.is_file():raise RuntimeError("No verified copy in the network")
    candidates=[v for v in json.loads(evidence_path.read_text(encoding="utf-8")) if v["approved"] and v["message"]==r["message"]]
    if len(candidates)!=1:raise RuntimeError("No verified copy in the network")
    record=candidates[0]
    q=f"business_discovery.username({record['page']}){{media.limit(100){{id,media_url,media_product_type}}}}"
    media=meta(a,"GET",a["ig_id"],{"fields":q})["business_discovery"]["media"]["data"]
    url=next((p["media_url"] for p in media if p["id"]==record["media_id"] and p["media_product_type"]=="REELS"),None)
    if not url:raise RuntimeError("Meta source unavailable")
    host=urlsplit(url)
    if host.scheme!="https" or not host.hostname.endswith((".fbcdn.net",".cdninstagram.com")):raise RuntimeError("Unexpected Meta video host")
    response=requests.get(url,timeout=45)
    if response.status_code!=200 or hashlib.sha256(response.content).hexdigest()!=record["sha256"]:raise RuntimeError("Meta source checksum differs")
    return url

def main():
    plan=json.loads((HERE/"plan.json").read_text(encoding="utf-8"))
    revision=(HERE/"asset_revision.txt").read_text().strip()
    targets=plan["accounts"]
    reels=plan["reels"]
    assert len(set(targets))==14 and [r["message"] for r in reels]==IDS
    deadline=datetime.fromisoformat(plan["deadline"])
    token,owners=config()
    acl={a["username"].lower():a for a in owners if a.get("token") and a.get("ig_id")}
    assert set(targets)<=set(acl)
    ledger=Ledger(token)
    state=ledger.data
    if "--status" in sys.argv:
        rows=[v for v in state["jobs"].values() if v["status"]=="confirmed"]
        print("confirmed",len(rows),"of",len(targets)*len(reels),"last",state.get("updated_cairo"),flush=True)
        if "GITHUB_ACTIONS" not in os.environ:
            (HERE/"ledger.json").write_text(json.dumps(state,ensure_ascii=False,indent=2),encoding="utf-8")
        return
    if now()>=deadline: return
    assert state["campaign"]=="ad-reels-20261205"
    pause_until=state.get("pause_until")
    if pause_until and datetime.fromisoformat(pause_until)>now():
        print("Meta backoff until",pause_until,flush=True);return
    lease=state.get("lease") or {}
    if lease and datetime.fromisoformat(lease["until"])>now():
        print("Another live worker holds the lease");return
    due=[r for r in reels if datetime.fromisoformat(r["publish_cairo"])<=now() and
         any(state["jobs"].get(f"{a}/{r['message']}",{}).get("status")!="confirmed" for a in targets)]
    if not due:
        print("No due Reels");return
    def wave_priority(wave):
        remaining=sum(state["jobs"].get(f"{n}/{wave['message']}",{}).get("status")!="confirmed" for n in targets)
        last=state.get("wave_attempts",{}).get(str(wave["message"]),"")
        return -remaining,last,wave["publish_cairo"]
    r=min(due,key=wave_priority)
    mid=r["message"]
    state.setdefault("wave_attempts",{})[str(mid)]=stamp()
    print("Due wave",mid,"at",stamp(),flush=True)
    state["lease"]={"worker":uuid.uuid4().hex,"until":(now()+timedelta(minutes=12)).isoformat()}
    ledger.checkpoint("захвачен слот")
    tasks={}
    for name in targets:
        rec=state["jobs"].setdefault(f"{name}/{mid}",{"account":name,"message":mid,"status":"pending"})
        if rec["status"]!="confirmed":tasks[name]=rec
    paused=False
    def group(names,op):
        def wrapped(name):
            nonlocal paused
            if paused or now()>=deadline:return None
            try:return op(name,tasks[name],acl[name])
            except MetaError as exc:
                tasks[name]["error"]=str(exc)
                if exc.code in RATE_CODES or exc.code==429:
                    paused=True
                    until=(now()+timedelta(seconds=exc.retry_after)).isoformat(timespec="seconds")
                    state["pause_until"]=max(until,state.get("pause_until") or until)
                return None
            except (KeyError,RuntimeError,ValueError) as exc:
                tasks[name]["error"]=type(exc).__name__+": "+str(exc)[:160]
                return None
        with ThreadPoolExecutor(max_workers=3) as pool:
            return [name for name,res in zip(names,pool.map(wrapped,names)) if res]
    def lookup(name,rec,a):
        matches=[p for p in feeds(a) if evidence(name,r,p)]
        if len(matches)>1:
            rec["error"]="multiple matching live Reels";return False
        if matches:
            confirm(rec,matches[0]);return False
        if rec.get("media_id"):
            p=meta(a,"GET",rec["media_id"],{"fields":FIELDS})
            if evidence(name,r,p):confirm(rec,p)
            return False
        return True
    def gate(name,rec,a):
        if rec.get("container_id") and not rec.get("media_id"):return True
        if not lookup(name,rec,a):return False
        checked=state.setdefault("identities",{}).get(name,{})
        if checked.get("id")==a["ig_id"] and checked.get("at") and now()-datetime.fromisoformat(checked["at"])<timedelta(minutes=25):
            return checked.get("quota_left",0)>0
        ident=meta(a,"GET",a["ig_id"],{"fields":"username,id"})
        if ident.get("username","").lower()!=name or ident.get("id")!=a["ig_id"]:raise RuntimeError("Account identity mismatch")
        quota=meta(a,"GET",a["ig_id"]+"/content_publishing_limit",{"fields":"quota_usage,config"})["data"][0]
        rec["quota"]=quota["quota_usage"]
        state["identities"][name]={"at":stamp(),"id":ident["id"],"quota_left":quota["config"]["quota_total"]-quota["quota_usage"]}
        if quota["quota_usage"]>=quota["config"]["quota_total"]:
            rec["error"]="Account publishing quota reached";return False
        return True
    available=group(list(tasks),gate)
    try:
        url=None
        if any(not tasks[n].get("container_id") for n in available):url=asset(token,revision,r)
        payload=None
        if url and os.environ.get("GITHUB_ACTIONS"):
            source=requests.get(url,timeout=50)
            if source.status_code!=200:raise RuntimeError("Private source is unavailable for transfer")
            payload=source.content
            oid=hashlib.sha1(b"blob "+str(len(payload)).encode()+b"\0"+payload).hexdigest()
            if oid not in {r["git_blob"],r.get("compact_blob")}:raise RuntimeError("Private transfer hash mismatch")
    except RuntimeError:
        state["lease"]=None
        ledger.checkpoint("ожидание исходника")
        raise
    def prepare(name,rec,a):
        if not rec.get("container_id"):
            fields={"media_type":"REELS","caption":r["caption"],"share_to_feed":"true"}
            if payload is not None:
                try:obj=meta(a,"POST",a["ig_id"]+"/media",{**fields,"upload_type":"resumable"})
                except MetaError as exc:
                    if exc.code!=100:raise
                    obj=meta(a,"POST",a["ig_id"]+"/media",{**fields,"video_url":url})
            else:obj=meta(a,"POST",a["ig_id"]+"/media",{**fields,"video_url":url})
            rec.update(container_id=obj["id"],status="processing",created_cairo=stamp(),transport="file" if obj.get("uri") else "url")
            if obj.get("uri"):
                u=urlsplit(obj["uri"])
                if u.scheme!="https" or u.netloc!="rupload.facebook.com" or u.path.rsplit("/",1)[-1]!=obj["id"]:raise RuntimeError("Unexpected Meta upload URI")
                try:
                    upload=requests.post(obj["uri"],data=payload,headers={"Authorization":"OAuth "+a["token"],"offset":"0","file_size":str(len(payload)),"Content-Type":"application/octet-stream"},timeout=100,allow_redirects=False)
                    if not upload.ok or upload.json().get("success") is not True:raise RuntimeError("Meta file transfer "+str(upload.status_code))
                except (requests.RequestException,ValueError):raise RuntimeError("Meta file transfer interrupted") from None
            rec.pop("error",None)
        return True
    waiting=group(available,prepare)
    ledger.checkpoint("записаны контейнеры")
    for attempt in range(8):
        if not waiting or paused or now()>=deadline:break
        if attempt or any(tasks[n].get("status")=="processing" for n in waiting):time.sleep(48)
        def ready(name,rec,a):
            info=meta(a,"GET",rec["container_id"],{"fields":"status_code,status"})
            code=info["status_code"]
            rec["container_status"]=code
            if code=="PUBLISHED":
                lookup(name,rec,a);return False
            if code in {"ERROR","EXPIRED"}:
                rec["error"]="Container "+code+" "+re.sub(r"https?://\S+","[URL]",info.get("status",""))[:240]
                if not rec.get("intent_cairo"):
                    rec.setdefault("failed_containers",[]).append(rec.pop("container_id"))
                    rec["status"]="pending"
                return False
            if code!="FINISHED":return False
            return lookup(name,rec,a)
        ready_names=group(waiting,ready)
        if ready_names and not paused:
            for n in ready_names: tasks[n].update(status="publishing",intent_cairo=stamp())
            ledger.checkpoint("сохранено намерение публикации")
            def publish(name,rec,a):
                obj=meta(a,"POST",a["ig_id"]+"/media_publish",{"creation_id":rec["container_id"]})
                rec.update(media_id=obj["id"],status="verifying")
                p=meta(a,"GET",obj["id"],{"fields":FIELDS})
                if evidence(name,r,p): confirm(rec,p)
                return True
            group(ready_names,publish)
            ledger.checkpoint("записаны ссылки Meta")
        waiting=[n for n in waiting if tasks[n].get("container_status")=="IN_PROGRESS" or (tasks[n].get("status")=="verifying")]
    state["lease"]=None
    ledger.checkpoint("итоги слота")
    confirmed=sum(x["status"]=="confirmed" for x in state["jobs"].values())
    print("Verified links",confirmed,"of 112",flush=True)
    for name,rec in tasks.items():
        print(name,mid,rec.get("permalink") or rec.get("error") or rec["status"],flush=True)
    if "GITHUB_ACTIONS" not in os.environ:
        (HERE/"ledger.json").write_text(json.dumps(state,ensure_ascii=False,indent=2),encoding="utf-8")

if __name__=="__main__":main()

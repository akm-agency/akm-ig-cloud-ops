"""Isolated Instagram Graph API Reels coauthor publisher. Dry-run by default."""
import argparse, datetime as dt, hashlib, json, os, re, sys, tempfile
from pathlib import Path
from urllib.parse import urlsplit
import fcntl

class StateError(Exception): pass
HANDLE=re.compile(r'^[A-Za-z0-9._]{1,30}$')
def validate_job(job, root, *, prepare=False):
    host=job.get("host")
    co=job.get("collaborators")
    if not isinstance(host,str) or not HANDLE.fullmatch(host) or not isinstance(co,list) or not 1<=len(co)<=3:
        raise ValueError("Host and one to three collaborators required")
    if any(not isinstance(c,str) or not HANDLE.fullmatch(c) for c in co):
        raise ValueError("Invalid collaborator handle")
    if len({c.lower() for c in co})!=len(co) or host.lower() in {c.lower() for c in co}:
        raise ValueError("Duplicate or self-collaborator")
    name=job.get("source_video","")
    f=(root/name).resolve()
    if not isinstance(name,str) or not f.is_relative_to(root.resolve()) or f.suffix.lower()!=".mp4" or not f.is_file():
        raise ValueError("Missing or invalid local MP4")
    with f.open("rb") as h:
        if hashlib.file_digest(h,"sha256").hexdigest()!=job.get("sha256"):
            raise ValueError("Video hash mismatch")
    if not isinstance(job.get("caption"),str): raise ValueError("Caption must be text")
    if job.get("requested_time_msk")!="ASAP":
        when=dt.datetime.fromisoformat(job["requested_time_msk"])
        if when.tzinfo is None: raise ValueError("Timezone required")
    if not prepare:
        cls=job.get("classification")
        if cls not in ("unbranded","paid","restricted_organic"): raise ValueError("Content classification unresolved")
        if cls in ("paid","restricted_organic") and (not job.get("audience_verified") or int(job.get("minimum_age",0))<18 or not job.get("compliance_evidence")):
            raise ValueError("Restricted content audience and authorization must be verified")
        if cls=="paid" and not job.get("sponsor_ids"): raise ValueError("Paid partner ID required")
    return f

def params_for(job):
    payload={"media_type":"REELS","upload_type":"resumable","share_to_feed":"true","caption":job["caption"],"collaborators":json.dumps(job["collaborators"],separators=(",",":"))}
    if job.get("classification")=="paid":
        payload.update(is_paid_partnership="true",branded_content_sponsor_ids=json.dumps(job["sponsor_ids"],separators=(",",":")))
    return payload

def protect_upload(uri,cid):
    u=urlsplit(uri)
    if u.scheme!="https" or u.netloc!="rupload.facebook.com" or u.path.split("/")[-1]!=str(cid) or u.username or u.password:
        raise ValueError("Untrusted Meta upload destination")
    return uri

class Meta:
    def __init__(self, account, version):
        self.account=account
        if not re.fullmatch(r'v\d+\.\d+',version): raise ValueError("Invalid API version")
        self.base="https://graph.facebook.com/"+version+"/"
        self.host_id=str(account["ig_id"])
        if not self.host_id.isdecimal(): raise ValueError("Invalid account ID")
        self.token=account["token"]
    def request(self,method,path,**params):
        import requests
        try:
            r=requests.request(method,self.base+path,headers={"Authorization":"Bearer "+self.token},timeout=45,allow_redirects=False,**({"params":params} if method=="GET" else {"data":params}))
            d=r.json()
        except (requests.RequestException,ValueError) as e:
            raise StateError("Meta request failed without a verified response") from None
        if not r.ok or "error" in d:
            err=d.get("error",{})
            # Log only exact requested collaborator handles mentioned in a tag error; never raw messages, URLs or tokens.
            hint=""
            if err.get("code")==210 and "collaborators" in params:
                try:
                    wanted=json.loads(params["collaborators"])
                    message=" ".join(str(err.get(k,"")) for k in ("message","error_user_title","error_user_msg")).lower()
                    matched=[h for h in wanted if isinstance(h,str) and HANDLE.fullmatch(h) and h.lower() in message]
                    if matched: hint=" affected requested handles="+",".join(matched)
                except (ValueError,TypeError): pass
            raise StateError(f"Meta HTTP {r.status_code} code {err.get('code')} subcode {err.get('error_subcode')}"+hint)
        return d
    def verify_host(self,expected):
        a=self.request("GET",self.host_id,fields="id,username")
        if a.get("username","").lower()!=expected.lower(): raise StateError("Token account mismatch")
    def create(self,j):
        d=self.request("POST",self.host_id+"/media",**params_for(j))
        return str(d["id"]), d["uri"]
    def upload(self,uri,cid,video):
        import requests
        protect_upload(uri,cid)
        try:
            with video.open("rb") as f:
                r=requests.post(uri,headers={"Authorization":"OAuth "+self.token,"offset":"0","file_size":str(video.stat().st_size),"Content-Type":"application/octet-stream"},data=f,timeout=120,allow_redirects=False)
            if not r.ok or not r.json().get("success"): raise StateError("Meta video upload not confirmed")
        except (requests.RequestException,ValueError): raise StateError("Meta upload response not verified") from None
    def status(self,cid): return self.request("GET",str(cid),fields="status_code")["status_code"]
    def publish(self,cid): return str(self.request("POST",self.host_id+"/media_publish",creation_id=cid)["id"])
    def receipt(self,mid): return self.request("GET",str(mid),fields="id,username,timestamp,permalink,media_product_type")

def process(meta,job,state,save,video,due):
    if state.get("media_id"):
        receipt=meta.receipt(state["media_id"])
    else:
        if state.get("intent"):
            raise StateError("Prior publish intent unresolved; reconcile manually; no duplicate retry")
        if not state.get("container"):
            cid,uri=meta.create(job)
            protect_upload(uri,cid)
            state.update(container=cid,status="upload_pending")
            save(state)
            meta.upload(uri,cid,video)
            state["status"]="processing"
            save(state)
        code=meta.status(state["container"])
        if code in ("ERROR","EXPIRED","PUBLISHED"): raise StateError("Container "+code+"; reconcile before retry")
        if code!="FINISHED" or not due:
            return
        state.update(intent=dt.datetime.now(dt.timezone.utc).isoformat(),status="publish_intent")
        save(state)
        state["media_id"]=meta.publish(state["container"])
        save(state)
        receipt=meta.receipt(state["media_id"])
    if str(receipt.get("id"))!=str(state["media_id"]) or receipt.get("media_product_type")!="REELS" or receipt.get("username","").lower()!=job["host"].lower() or not receipt.get("permalink") or not receipt.get("timestamp"):
        raise StateError("Published receipt incomplete")
    state.update(status="host_published_collabs_pending",receipt=receipt,invited=job["collaborators"])
    save(state)

def atomic_json(path,doc):
    fd,tmp=tempfile.mkstemp(dir=path.parent,prefix=".collab_state_")
    try:
        with os.fdopen(fd,"w") as f:
            json.dump(doc,f,indent=2,ensure_ascii=False);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("plan",type=Path);ap.add_argument("--assets",type=Path,required=True)
    ap.add_argument("--state",type=Path);ap.add_argument("--prepare",action="store_true");ap.add_argument("--publish",action="store_true")
    ap.add_argument("--api-version",default="v27.0")
    args=ap.parse_args()
    jobs=json.loads(args.plan.read_text())["jobs"]
    live=args.prepare or args.publish
    assets=[validate_job(j,args.assets,prepare=not live) for j in jobs]
    keys=[j.get("key") or j["host"]+":"+j["sha256"] for j in jobs]
    if len(set(keys))!=len(keys): raise ValueError("Duplicate job key")
    if not live:
        for j in jobs: print(j["host"],j["requested_time_msk"],j["source_video"],"coauthors:",",".join(j["collaborators"]), "DRY_RUN")
        return
    if not args.state: raise ValueError("Live mode requires private durable state path")
    accounts={a["username"].lower():a for a in json.loads(os.environ["META_ACCOUNTS_JSON"])}
    if any(j["host"].lower() not in accounts for j in jobs): raise StateError("Host connection missing")
    args.state.parent.mkdir(parents=True,exist_ok=True)
    lock=args.state.with_suffix(".lock")
    with lock.open("a") as f:
        fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        ledger=json.loads(args.state.read_text()) if args.state.exists() else {}
        for j,key,asset in zip(jobs,keys,assets):
            m=Meta(accounts[j["host"].lower()],args.api_version)
            m.verify_host(j["host"])
            row=ledger.setdefault(key,{})
            def save(s): ledger[key]=s;atomic_json(args.state,ledger)
            now=dt.datetime.now(dt.timezone.utc)
            when=j["requested_time_msk"]
            due=args.publish and (when=="ASAP" or dt.datetime.fromisoformat(when)<=now)
            process(m,j,row,save,asset,due)
            print(key,row.get("status","pending"))
if __name__=="__main__":
    try: main()
    except (ValueError,StateError,KeyError,OSError) as exc:
        # Never output arbitrary account dictionaries, token, or service response bodies.
        print("Stopped:",str(exc) if isinstance(exc,(ValueError,StateError)) else type(exc).__name__,file=sys.stderr)
        sys.exit(1)

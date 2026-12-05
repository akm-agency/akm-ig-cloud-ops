"""Import encrypted files into verified, per-clip private GitHub refs."""
import base64,hashlib,json,os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit
import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from release import GH, github

def main():
    link_secret=os.environ.get("AD_TRANSIT_LINKS","")
    key_secret=os.environ.get("AD_TRANSIT_KEY","")
    if not link_secret or not key_secret:return
    links=json.loads(link_secret)
    manifest=json.loads((Path(__file__).parent/"manifest.json").read_text())
    plan=json.loads((Path(__file__).parent/"plan.json").read_text())
    target={str(r["message"]):r for r in plan["reels"]}
    token=os.environ["GITHUB_TOKEN"]
    aes=AESGCM(base64.b64decode(key_secret))
    def one(mid):
        r=target[mid]
        ref="ad-verified-20261205-"+mid
        loc=GH+"/contents/"+r["file"]
        try:
            verify=github("GET",loc,token,params={"ref":ref})
            if verify["sha"]!=r["compact_blob"]:raise ValueError("Prior source mismatch")
            print("Stored",mid,flush=True);return
        except RuntimeError:pass
        url=links[mid]
        if urlsplit(url).scheme!="https" or urlsplit(url).hostname!="raw.githubusercontent.com":raise ValueError("Unexpected transfer host")
        result=requests.get(url,timeout=60)
        if result.status_code!=200:raise ValueError(f"Temporary link unavailable {mid} {result.status_code}")
        blob=result.content
        if hashlib.sha256(blob).hexdigest()!=manifest[mid]["cipher_sha256"]:raise ValueError("Ciphertext hash mismatch")
        raw=aes.decrypt(blob[:12],blob[12:],mid.encode())
        if hashlib.sha256(raw).hexdigest()!=manifest[mid]["clear_sha256"]:raise ValueError("Plaintext hash mismatch")
        oid=github("POST",GH+"/git/blobs",token,json={"encoding":"base64","content":base64.b64encode(raw).decode()})["sha"]
        if oid!=r["compact_blob"]:raise ValueError("GitHub payload hash mismatch")
        tree=github("POST",GH+"/git/trees",token,json={"tree":[{"type":"blob","mode":"100644","path":r["file"],"sha":oid}]})["sha"]
        commit=github("POST",GH+"/git/commits",token,json={"tree":tree,"message":"Проверенный рекламный ролик "+mid,"parents":[]})["sha"]
        try:github("POST",GH+"/git/refs",token,json={"ref":"refs/heads/"+ref,"sha":commit})
        except RuntimeError:pass
        final=github("GET",loc,token,params={"ref":ref})
        if final["sha"]!=oid or final["size"]!=len(raw):raise ValueError("Final media verification failed")
        print("Private media imported",mid,len(raw),flush=True)
    with ThreadPoolExecutor(3) as pool:
        for mid,future in [(m,pool.submit(one,m)) for m in sorted(links)]:
            try:future.result()
            except Exception as e:print("Import deferred",mid,type(e).__name__,flush=True)
if __name__=="__main__":main()

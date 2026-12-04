"""Host the private publisher and send only encrypted review assets to the Radar mailbox."""
import hashlib
import json
import os
import re
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import requests

ROOT = Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT / "publisher"))
import runner
from transport import Radar, git, unseal

SITE = "https://akm-cloud-clock.divineguild.chatgpt.site"
PUBLIC_REPO = "https://github.com/akm-agency/akm-ig-radar.git"


def direct_radar(repo,key,token):
    repo = Path(repo).resolve()
    helper = ROOT / "publisher/radar_credential.py"
    command = "!" + shlex.quote(Path(sys.executable).as_posix()) + " " + shlex.quote(helper.as_posix())
    git(repo,"remote","add","origin",PUBLIC_REPO)
    # Clear inherited helpers. Git passes the exact host and repository path to our
    # helper on its credential protocol stdin; no secret is written to git config.
    git(repo,"config","--local","credential.helper","")
    git(repo,"config","--local","--add","credential.helper",command)
    git(repo,"config","--local","credential.useHttpPath","true")
    git(repo,"config","--local","http.followRedirects","false")
    git(repo,"config","--local","remote.origin.promisor","true")
    git(repo,"config","--local","remote.origin.partialclonefilter","blob:none")
    return Radar(repo,key,git_env={"AKM_RADAR_REPO_CREDENTIAL":token})


class SiteRadar(Radar):
    def __init__(self, repo, key):
        super().__init__(repo,key)
        if os.environ.get("SITE_URL","").rstrip("/") != SITE:
            raise RuntimeError("Unexpected private Site origin")
        self.headers = {"OAI-Sites-Authorization":"Bearer " + os.environ["SITE_BEARER"]}
        self.entries = {}

    def request(self, method, path, **kw):
        url = SITE + "/api/export/" + quote(path, safe="/")
        result = requests.request(method,url,headers=self.headers,timeout=40,allow_redirects=False,**kw)
        if 300 <= result.status_code < 400:
            raise RuntimeError("Private Site unexpectedly redirected the API")
        return result

    def ref(self, branch, optional=False):
        if branch != "pulse-cloud":
            return super().ref(branch,optional)
        r = self.request("GET","manifest.json")
        if r.status_code == 404 and optional:
            self.entries = {}
            return None
        r.raise_for_status()
        manifest = r.json()
        self.entries = {f["path"]:f for f in manifest["files"]}
        return "site-catalog"

    def files(self, ref):
        if ref == "site-catalog":
            return set(self.entries)
        return super().files(ref)

    def blob(self, ref, path):
        if ref != "site-catalog":
            return super().blob(ref,path)
        record = self.entries[path]
        route = f"snapshots/{record['sha256']}.enc" if path == "cards.enc" else path
        r = self.request("GET", route)
        r.raise_for_status()
        if hashlib.sha256(r.content).hexdigest() != record["sha256"]:
            raise RuntimeError("Wrong encrypted revision from Site")
        return r.content

    def update(self, branch, base, changes):
        if branch != "pulse-cloud":
            raise ValueError("Unexpected public branch update")
        if not changes:
            return base
        def send(item):
            path, data = item
            if not data.startswith(b"AKM1"):
                raise ValueError("Only sealed review files may leave the private checkout")
            digest = hashlib.sha256(data).hexdigest()
            if path == "cards.enc":
                self.request("PUT",f"snapshots/{digest}.enc",data=data).raise_for_status()
                self.request("PUT",path,data=data).raise_for_status()
            else:
                match = re.fullmatch(r"frames/[a-z0-9_.]{1,30}__cloud-[a-z0-9-]{1,96}/([a-f0-9]{64})\.enc",path)
                if not match or hashlib.sha256(unseal(data,self.key)).hexdigest() != match[1]:
                    raise ValueError("Reviewed frame does not match its immutable path")
                saved = self.request("PUT",path,data=data)
                if saved.status_code == 409 and saved.json().get("error") == "object_conflict":
                    # An earlier run may have uploaded the identical JPEG with another
                    # nonce before it could commit the manifest. Keep its ciphertext.
                    existing = self.request("GET",path)
                    existing.raise_for_status()
                    data = existing.content
                    if hashlib.sha256(unseal(data,self.key)).hexdigest() != match[1]:
                        raise ValueError("An existing immutable frame has a different plaintext digest")
                    digest = hashlib.sha256(data).hexdigest()
                else:
                    saved.raise_for_status()
            return path,{"path":path,"sha256":digest,"bytes":len(data)}
        with ThreadPoolExecutor(max_workers=5) as pool:
            files = dict(pool.map(send,changes.items()))
        self.entries.update(files)
        manifest = {"version":1,"files":[self.entries[k] for k in sorted(self.entries)]}
        self.request("PUT","manifest.json",json=manifest).raise_for_status()
        print(f"Encrypted review mailbox verified: {len(self.entries)} files",flush=True)
        return "site-catalog"


if __name__ == "__main__":
    from review.inbox import ReviewInbox
    token = os.environ.pop("RADAR_CONTENTS_TOKEN",None)
    with tempfile.TemporaryDirectory() as scratch:
        subprocess.run(["git","init","--quiet",scratch],check=True)
        sys.argv.extend(["--radar",scratch])
        if "--export-mailbox" in sys.argv:
            sys.argv.remove("--export-mailbox")
            sys.argv.append("--panel-only")
            os.environ["RADAR_INBOX_REMOTE"]=PUBLIC_REPO
            runner.main(radar_factory=SiteRadar,ensure_ui=lambda _: None)
        elif token:
            print("Radar transport: repository-scoped Git",flush=True)
            os.environ["RADAR_INBOX_REMOTE"]="origin"
            runner.main(radar_factory=lambda repo,key: ReviewInbox(ROOT,direct_radar(repo,key,token)))
        else:
            print("Private review desk; reading public and private editor decisions",flush=True)
            os.environ["RADAR_INBOX_REMOTE"]=PUBLIC_REPO
            runner.main(radar_factory=lambda repo,key: ReviewInbox(ROOT,Radar(repo,key)),
                        ensure_ui=lambda _: None,update_panel=lambda *_: None)

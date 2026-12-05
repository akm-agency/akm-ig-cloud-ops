"""Read both approval sources from their current remote revisions before every publish."""
import json
import re
import subprocess
from datetime import datetime


LEDGER = "cloud_state/review_inbox/decisions.json"
DEC05_HOLDS = "cloud_state/dec05_editor/editor_holds.json"


def instant(value):
    at = datetime.fromisoformat(value.replace("Z","+00:00"))
    if at.tzinfo is None:
        raise ValueError("Decision requires an explicit timezone")
    return at


def merged_maps(public, private):
    decisions = dict(public["decisions"])
    for key, own in private.items():
        web = decisions.get(key)
        if not web:
            decisions[key] = own
            continue
        if web.get("decision")=="uploaded":
            continue
        # Refuse to authorize an ambiguous order, including malformed timestamps.
        try:
            a, b = instant(own["at"]), instant(web["at"])
        except (ValueError, TypeError, AttributeError, KeyError):
            decisions[key] = {}
            continue
        if a > b:
            decisions[key] = own
        elif a == b and own != web:
            if web.get("decision") in {"unapprove","reject","rework","uploaded"}:
                decisions[key] = web
            elif own.get("decision") in {"unapprove","reject","rework"}:
                decisions[key] = own
            else:
                decisions[key] = {}
    return {**public,"decisions":decisions}


def git(root, *args, output=True):
    proc = subprocess.run(["git","-C",str(root),*args],capture_output=True,timeout=100)
    if proc.returncode and output:
        raise RuntimeError("Private review Git operation failed: " + args[0])
    return proc.stdout if output else proc.returncode


class ReviewInbox:
    def __init__(self, root, radar):
        self.root, self.radar = root, radar
        self.private_head, self.ledger = None,None
        self.editor_holds = {}

    def __getattr__(self, attr):
        return getattr(self.radar,attr)

    def inbox(self):
        public = self.radar.inbox()
        head = git(self.root,"ls-remote","--exit-code","origin","refs/heads/main").decode().split()[0]
        if not re.fullmatch(r"[a-f0-9]{40}",head):
            raise ValueError("Unexpected private main revision")
        if self.private_head != head:
            if git(self.root,"cat-file","-e",head+"^{tree}",output=False):
                git(self.root,"fetch","--no-tags","--depth=1","origin",head)
            exists = git(self.root,"ls-tree","--name-only",head,"--",LEDGER).decode().strip()
            parsed = json.loads(git(self.root,"show",head+":"+LEDGER)) if exists else {}
            if not isinstance(parsed,dict) or not all(isinstance(v,dict) for v in parsed.values()):
                raise ValueError("Invalid private review ledger")
            exists = git(self.root,"ls-tree","--name-only",head,"--",DEC05_HOLDS).decode().strip()
            holds = json.loads(git(self.root,"show",head+":"+DEC05_HOLDS)) if exists else {}
            if not isinstance(holds,dict) or not all(isinstance(v,str) and v.strip() for v in holds.values()):
                raise ValueError("Invalid Dec 5 editorial holds")
            self.editor_holds = holds
            self.private_head,self.ledger = head,parsed
        current = merged_maps(public,self.ledger)
        current["editor_holds"] = self.editor_holds
        for key, reason in self.editor_holds.items():
            prior = current["decisions"].get(key) or {}
            if prior.get("decision") == "approved" and "__cloud-dec05-verified-" in key:
                current["decisions"][key] = {**prior,"decision":"rework","comment":reason}
        return current

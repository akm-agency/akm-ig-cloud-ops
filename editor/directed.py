"""One pre-researched editorial assignment; uses the same model and final admission gates."""
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from html.parser import HTMLParser
from urllib.parse import urlsplit

from . import media
from .provider import Rejected, Unavailable


class Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip=False
        self.words=[]

    def handle_starttag(self, tag, attrs):
        if tag in ("script","style"):
            self.skip=True

    def handle_endtag(self,tag):
        if tag in ("script","style"):
            self.skip=False

    def handle_data(self,data):
        if not self.skip:
            self.words.append(data)


@lru_cache(maxsize=24)
def primary_source(url):
    if urlsplit(url).hostname not in {"www.nps.gov","npgallery.nps.gov"}:
        raise ValueError("Unexpected assigned archive")
    body=media.download(url,"text/html",4_000_000)
    if not body:
        raise Unavailable("Assigned primary archive temporarily unavailable")
    visible=Text()
    visible.feed(body.decode("utf-8","replace"))
    return " ".join(" ".join(visible.words).split())


def evidence(item):
    i,row=item
    results=[]
    for ref in row["sources"]:
        text=primary_source(ref["url"])
        position=text.lower().find(ref["anchor"].lower())
        if position<0:
            continue
        excerpt=text[max(0,position-140):position+710]
        results.append({"url":ref["url"],"title":"National Park Service archival record",
                        "snippet":excerpt,"contiguous_archive_passage":True})
    if not results:
        raise Rejected(f"Assigned primary source did not substantiate row {i}")
    return {"slide":i,"results":results}


def photos(item,directory):
    i,row=item
    with ThreadPoolExecutor(max_workers=3) as pool:
        found=list(pool.map(lambda pair:media.candidate(pair[1],directory,i,pair[0]),enumerate(row["photos"])))
    hits=[p for p in found if p]
    if not hits:
        raise Rejected(f"No verified assigned archive photo for row {i}")
    return hits


def can_assign(brief, ledger, channels, inventories, limit, current):
    account=brief.get("account")
    consumed=brief["id"] in ledger.get("directed_attempts",{})
    prior=[r for r in ledger.get("attempts",[]) if r.get("pilot_id")==brief["id"]]
    # The first deployed version incorrectly required a choice between topics for a fixed assignment.
    # One technical continuation is eligible only for that error, before any visual or quality review.
    recover=(len(prior)==1 and prior[0].get("reason")=="Writer did not identify the researched story"
             and not prior[0].get("first_review") and not prior[0].get("technical_recovery"))
    return (account in channels and (not consumed or recover)
            and current<brief["expires_at"]
            and sum(p.get("status") in ("ready","approved","scheduled","publishing") for p in inventories[account])<limit)

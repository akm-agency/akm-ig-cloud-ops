"""Attach captioned photographs from an institution's article to reserve briefs."""
from html.parser import HTMLParser
import re
from urllib.parse import urljoin, urlsplit

IGNORE = set("with from this that photograph photographs museum archive history collection original actually photograph event after before what through images photo image official historic".split())
SKIP = re.compile(r"(?:logo|favicon|tracking|avatar|/icons?/|/social[-_]|\.svg(?:\?|$))",re.I)


def words(label):
    return set(re.findall(r"[a-z0-9]{3,}", label.lower())) - IGNORE


class Photos(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = []
        self.figure = None
        self.caption = False
        self.blocked = 0

    def handle_starttag(self, tag, attrs):
        at = dict(attrs)
        if tag in {"header","nav","footer","aside"}:
            self.blocked += 1
        if self.blocked:
            return
        if tag == "figure":
            self.figure = {"imgs":[],"text":[]}
        elif tag == "figcaption" and self.figure is not None:
            self.caption = True
        elif tag == "img":
            url = at.get("data-src") or at.get("data-original") or at.get("data-lazy-src") or at.get("src") or ""
            srcset = at.get("data-srcset") or at.get("srcset") or ""
            larger = re.findall(r"([^,\s]+)\s+(\d+)w",srcset)
            if larger:
                url = max(larger,key=lambda item:int(item[1]))[0]
            label = " ".join((at.get("alt") or "").split())
            if url and not SKIP.search(url):
                if self.figure is None:
                    self.items.append((url,label,""))
                else:
                    self.figure["imgs"].append((url,label))

    def handle_endtag(self, tag):
        if tag in {"header","nav","footer","aside"}:
            self.blocked = max(0,self.blocked - 1)
        if tag == "figcaption":
            self.caption = False
        if tag == "figure" and self.figure is not None:
            caption = " ".join(" ".join(self.figure["text"]).split())
            for url,label in self.figure["imgs"]:
                specific = caption if len(self.figure["imgs"]) == 1 else ""
                self.items.append((url,label,specific))
            self.caption = False
            self.figure = None

    def handle_data(self,data):
        if self.caption and self.figure is not None:
            self.figure["text"].append(data)


def trusted(url, domains):
    host = (urlsplit(url).hostname or "").lower()
    return url.startswith("https://") and any(host == d or host.endswith("." + d) for d in domains)


def attach(job,media):
    domains = job["primary_domains"]
    subject = job["topic"]
    query = subject[:96] + " archive photos (" + " OR ".join("site:"+d for d in domains[:3]) + ")"
    results = media.search(query,"search").get("organic",[])
    photos, pages, gallery = {}, set(), {}
    for result in results[:6]:
        page = result.get("link","")
        if page in pages or not trusted(page,domains) or page.lower().endswith(".pdf"):
            continue
        pages.add(page)
        if len(pages)>4:
            break
        body=media.download(page,"text/html",1800000)
        if not body:
            continue
        parser=Photos()
        parser.feed(body.decode("utf8","replace"))
        for src,alt,caption in parser.items:
            image=urljoin(page,src)
            if not image.startswith("https://") or SKIP.search(image):
                continue
            printed = bool(caption)
            caption = " ".join((caption or alt).split())[:460]
            if len(words(caption))<5 or len(caption)<36:
                continue
            key=(urlsplit(image).hostname,urlsplit(image).path)
            title=result.get("title","")[:170]
            photos.setdefault(key,(image,page,alt[:220],caption,title))
            if photos[key][1]==page and printed and len(words(caption))>=9 and len(words(subject) & words(title))>=3:
                gallery.setdefault(page,{})[caption.casefold()]=key
    selected=set()
    for row in job["rows"]:
        if row.get("photos"):
            continue
        frame = words(row["query"]) - words(subject)
        ranked=[]
        for key,(image,page,alt,cap,title) in photos.items():
            if key in selected:
                continue
            specific = len(frame & words(alt+" "+cap))
            topic = len(words(subject) & words(title+" "+cap))
            if specific and topic >= 2:
                ranked.append((specific,topic,key,image,page,alt,cap,title))
        if not ranked:
            continue
        _,_,key,image,page,alt,cap,title=max(ranked)
        selected.add(key)
        row["photos"]=[{"url":image,"page":page,"title":cap}]
        if len(cap)>=55:
            row.setdefault("sources",[]).append({"url":page,"title":title,"snippet":cap})
    # A named institutional gallery can supply a better photographed detail than a speculative brief.
    # Use only individually captioned figures from a single gallery with five distinct captions.
    dense = sorted((keys for keys in gallery.values() if len(keys)>=5),key=len,reverse=True)
    if dense:
        available = [key for key in dense[0].values() if key not in selected]
        empty = [row for row in job["rows"] if not row.get("photos")]
        for row,key in zip(empty,available):
            image,page,_,cap,title = photos[key]
            row.update(query=cap[:175],photos=[{"url":image,"page":page,"title":cap}],
                       sources=[{"url":page,"title":title,"snippet":cap}])
            selected.add(key)
    return len(selected)

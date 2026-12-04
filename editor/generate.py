"""python -m editor.generate --root . --limit 1"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time

from PIL import Image

from . import directed, editorial, media
from .provider import Models, Rejected, Unavailable, read, save


HERE = Path(__file__).resolve().parent
DAILY_ATTEMPT_CAP = 40
ACTIVE = {"ready","approved","scheduled","publishing"}


def now():
    return datetime.now(timezone.utc)


@contextmanager
def lock(path):
    # Hosted workflows must also share their git-state commit concurrency group.
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            if not path.stat().st_size:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield
    finally:
        handle.close()


def inventory(root, account):
    posts=[]
    for path in sorted((root/"cloud_state/posts"/account).glob("*/publish.json")):
        manifest=read(path,{})
        delivery=read(path.parent/"delivery.json",{})
        posts.append({**manifest,"status":delivery.get("status") or manifest.get("status"),
                      "permalink":delivery.get("permalink")})
    return posts


def current_context(channel, account, posts, results):
    """Attach actual like-for-like cloud outcomes when a measured post can be identified."""
    indexed={}
    examples=channel["examples"]
    for row in [*examples.get("historical_examples",[]),*examples.get("recent_tests",[]),*posts]:
        url=row.get("permalink") or row.get("url") or row.get("link") or ""
        found=re.search(r"/p/([A-Za-z0-9_-]+)/?",url)
        title=row.get("title") or row.get("headline") or row.get("caption_excerpt")
        if found and title:
            indexed[found[1]]=title
    matched=[]
    for result in results:
        if result.get("account")!=account or result.get("product")!="FEED" or result.get("format")!="CAROUSEL_ALBUM":
            continue
        code=result.get("code")
        if code not in indexed:
            continue
        bench=result.get("benchmarks") or {}
        matched.append({"url":f"https://www.instagram.com/p/{code}/","headline":indexed[code],
                        "age_hours":result.get("age_hours"),"shares":result.get("shares"),"follows":result.get("follows"),
                        "benchmarks":{k:bench[k] for k in ("reach","shares_per_1000","follows_per_1000") if k in bench}})
    return {**channel,"examples":{**examples,"cloud_measured_24_72_hours":matched[-24:]}}


def choose(channels, inventories, ledger, target):
    options = []
    for account in channels:
        stock = sum(p.get("status") in ACTIVE for p in inventories[account])
        if stock < target:
            options.append((stock,ledger.get("last_attempt",{}).get(account,0),account))
    return min(options)[-1] if options else None


def seen_titles(channel, posts, attempts):
    cutoff = (now()-timedelta(days=30)).date().isoformat()
    rows = [entry["title"] for entry in sorted(channel["headlines"],key=lambda r:r["date"]) if entry["date"]>=cutoff]
    rows.extend(r["title"] for r in attempts if r.get("title") and r["at"][:10]>=cutoff)
    for p in posts:
        if str(p.get("created_at",""))[:10]>=cutoff:
            rows.extend(x for x in (p.get("title"),p.get("topic")) if isinstance(x,str))
    return list(dict.fromkeys(rows))


def selection(rows, picks):
    ids=picks.get("picks")
    if not isinstance(ids,list) or len(ids)!=len(rows):
        raise Rejected("Incomplete visual selection")
    chosen=[]
    for options,key in zip(rows,ids):
        pick=next((r for r in options if r["id"] == key),None)
        if pick and any(old and (old["url"]==pick["url"] or (old["hash"]^pick["hash"]).bit_count()<=6) for old in chosen):
            pick=None
        chosen.append(pick)
    return chosen


def selected(rows,picks):
    chosen=selection(rows,picks)
    if not all(chosen):
        raise Rejected("Duplicate photo or missing documentary frame")
    return chosen


def choose_photos(cards,rows,workspace,models):
    if sum(not row for row in rows)>3:
        raise Rejected("Too few cards have a documentary photo")
    contact=workspace/"photos.jpg"
    media.contact(rows,contact)
    reply=models.ask("picture_editor",editorial.pick_prompt(cards,rows),[contact])
    chosen=selection(rows,reply)
    missing=[i for i,row in enumerate(chosen) if not row]
    if not missing:
        return chosen
    if len(missing)>3:
        raise Rejected("Too few suitable documentary frames")
    # Try the writer's alternate documentary subject for the affected rows only.
    # Preserve the other verified selections. The final critic still sees every rendered card.
    rejected=[{"slide":i,"text":cards[i]["text"],"already_tried":cards[i].get("image_queries",[])} for i in missing]
    repl=models.ask("photo_search","Find one new concrete Google Images search for each failed row. Select a distinct"
                    " documentary photograph central to that sentence (an identified person, original archival"
                    " record, actual venue or public collection), readily available from an official public source."
                    " No stock, AI, generic reenactments or invented URLs. Return JSON searches:[{slide,query}]. Rows: "+
                    editorial.compact(rejected)).get("searches")
    if not isinstance(repl,list):
        raise Rejected("Incomplete alternate documentary searches")
    queries={r["slide"]:r.get("query") for r in repl if isinstance(r,dict) and type(r.get("slide")) is int}
    for i in missing:
        query=queries.get(i)
        if not isinstance(query,str) or not 5<=len(query)<=210:
            raise Rejected("Missing alternate documentary query")
        replacement={**cards[i],"image_queries":[cards[i].get("image_queries",[""])[0],query]}
        rows[i]=media.photo_candidates((i,replacement),workspace,alternate=True)
    for i,row in enumerate(chosen):
        if row:
            rows[i]=[row]
    media.contact(rows,contact)
    return selected(rows,models.ask("picture_editor",editorial.pick_prompt(cards,rows),[contact]))


def research_pitches(account,channel,models,seen):
    pitches=models.ask("research_editor",editorial.pitch_prompt(account,channel,seen)).get("pitches")
    fields=("query","image_query","tension","payoff","cover_photo")
    if (not isinstance(pitches,list) or len(pitches)!=2 or
            any(not isinstance(p,dict) or any(not isinstance(p.get(k),str) or len(p[k].strip())<8 for k in fields) for p in pitches)):
        raise Rejected("No grounded story pitches")
    with ThreadPoolExecutor(max_workers=2) as pool:
        research=list(pool.map(media.pitch_evidence,enumerate(pitches)))
    research=[row for row in research if row["available_photo_subjects"]]
    if not research:
        raise Rejected("Neither pitch has a findable real cover photograph")
    return research


def prepare(root, account, channel, models, seen, attempt, pending):
    brief=read(HERE/"directed.json",{}) if attempt.get("pilot_id") else {}
    if brief:
        if brief.get("account")!=account or brief["id"]!=attempt["pilot_id"]:
            raise Rejected("The assigned brief changed after reservation")
        with ThreadPoolExecutor(max_workers=3) as pool:
            verified=list(pool.map(directed.evidence,enumerate(brief["cards"])))
        research=[{"slide":0,"editorial_assignment":brief["assignment"],"topic":brief["topic"],
                   "approved_storyboard":[{"row":i,"editorial_direction":card["direction"],"photo_captions":
                                          [x["title"] for x in card["photos"]]} for i,card in enumerate(brief["cards"])],
                   "available_photo_subjects":brief["cards"][0]["photos"],"sources":verified}]
        channel={**channel,"examples":{"historical_examples":[brief["reference"]]}}
    else:
        research=research_pitches(account,channel,models,seen)
    prompt,refs=editorial.writer_prompt(account,channel,seen,research)
    if brief:
        prompt+="\nThis is a directed assignment. Cover and six body cards must exactly follow the seven numbered storyboard rows in order. Use the real audience choice and the photographed consequence. Your role is to WRITE the finished English copy."
    spec=editorial.validate(models.ask("writer",prompt),refs,seen)
    picked=research[0] if brief else next((row for row in research if row["slide"]==spec.get("research_id")),None)
    if brief:
        visible=" ".join([spec["topic"],spec["title"],*[card["text"] for card in spec["cards"]]]).casefold()
        if any(term.casefold() not in visible for term in brief.get("required_terms",[])):
            raise Rejected("Copy did not cover the named editorial assignment")
    if not picked:
        raise Rejected("Writer did not identify the researched story")
    spec["cards"][0]["seed_photos"]=picked["available_photo_subjects"]
    attempt.update(title=spec["title"], topic=spec["topic"])
    # Outside the git-persisted queue. Even SIGKILL during rendering cannot commit rejected material.
    with tempfile.TemporaryDirectory(prefix=".cloud-editor-draft-", dir=root) as tmp:
        workspace=Path(tmp)
        stage=workspace/"approved_material"
        stage.mkdir()
        cards=spec["cards"]
        if brief:
            if len(cards)!=len(brief["cards"]):
                raise Rejected("Writer changed the assigned storyboard length")
            evidence=verified
            spec["assignment"]=brief["assignment"]
            for card,direction in zip(cards,brief["cards"]):
                card["fact_query"]=direction["fact_query"]
                card["editorial_direction"]=direction["direction"]
        else:
            with ThreadPoolExecutor(max_workers=4) as pool:
                evidence=list(pool.map(media.source_evidence,enumerate(cards)))
        grounded=models.ask("copy_editor",editorial.grounded_prompt(spec,evidence))
        texts=grounded.get("cards")
        if not isinstance(texts,list) or len(texts)!=len(cards):
            raise Rejected("Fact edit changed the card count")
        if any(not isinstance(t,str) for t in texts) or not isinstance(grounded.get("caption"),str):
            raise Rejected("Invalid source-checked copy")
        texts,spec["caption"]=editorial.sentence_case(texts,grounded["caption"],models)
        for c,t in zip(cards,texts):
            c["text"]=t
        editorial.validate(spec,refs,seen)
        with ThreadPoolExecutor(max_workers=3) as pool:
            if brief:
                rows=list(pool.map(lambda item:directed.photos(item,workspace),enumerate(brief["cards"])))
            else:
                rows=list(pool.map(lambda item:media.photo_candidates(item,workspace),enumerate(cards)))
        if brief:
            sheet=workspace/"archival-photos.jpg"
            media.contact(rows,sheet)
            picks=selected(rows,models.ask("picture_editor",editorial.pick_prompt(cards,rows),[sheet]))
        else:
            picks=choose_photos(cards,rows,workspace,models)
        originals=[{k:r[k] for k in ("id","title","url","page")} for r in picks]
        slides=media.render(texts,picks,account,channel["display_name"],HERE/"avatars",stage/"slides")
        (stage/"photos").mkdir()
        for i,pick in enumerate(picks):
            shutil.copyfile(pick["path"],stage/"photos"/f"{i:02d}.jpg")
        hashes=[hashlib.sha256(p.read_bytes()).hexdigest() for p in slides]
        save(stage/"editorial.json",{"spec":spec,"sources":evidence,"research":research,"photos":originals,"models":models.used,
                                     "pilot_id":attempt.get("pilot_id"),"pilot_reference":brief.get("reference"),
                                     "slide_sha256":hashes,"prepared_at":now().isoformat()})
        pending.parent.mkdir(parents=True,exist_ok=True)
        stage.rename(pending)


def revise_copy(root,pending,account,channel,models,record,review):
    """One source-constrained copy edit. A fresh independent review is mandatory afterwards."""
    spec=record["spec"]
    original=[r["text"] for r in spec["cards"]]
    prompt=editorial.grounded_prompt(spec,record["sources"])+f"""
The first independent mobile reader found these concrete weaknesses: {editorial.compact(review.get("blocking"))},
{review.get("worst","")}. Rebuild the hook and closing payoff for a specific recipient in @{account}.
The previous share/follow estimate was {editorial.compact(review.get("parts"))}. Inspect the attached finished cards:
the photos and their slide numbers are fixed. Do not introduce a claim or a subject unsupported by that row's
sources and image. The new draft must improve the actual reading experience. Leave the count and order fixed."""
    old_slides=sorted((pending/"slides").glob("*.jpg"))[:-1]
    prompt+=f" Return precisely {len(original)} editorial sentences, including cover index 0. The automatic FOLLOW page is excluded."
    fixed=models.ask("revision",prompt,old_slides)
    texts,caption=fixed.get("cards"),fixed.get("caption")
    if not isinstance(texts,list) or any(not isinstance(t,str) for t in texts) or not isinstance(caption,str):
        raise Rejected("Copy revision returned invalid text")
    if len(texts)!=len(original):
        raise Rejected(f"Copy revision returned {len(texts)} cards; expected {len(original)}")
    if texts==original:
        raise Rejected("Copy revision repeated every previously rejected card")
    texts,caption=editorial.sentence_case(texts,caption,models)
    spec={**spec,"caption":caption,"cards":[{**row,"text":text} for row,text in zip(spec["cards"],texts)]}
    reference=spec["editorial_test"]["reference_url"]
    editorial.validate(spec,[reference] if reference else [],[])
    dest=pending/"revised"
    with tempfile.TemporaryDirectory(prefix=".cloud-editor-revision-",dir=root) as tmp:
        revision=Path(tmp)/"version"
        revision.mkdir()
        photos=[{"path":p} for p in sorted((pending/"photos").glob("*.jpg"))]
        slides=media.render(texts,photos,account,channel["display_name"],HERE/"avatars",revision/"slides")
        hashes=[hashlib.sha256(p.read_bytes()).hexdigest() for p in slides]
        save(revision/"editorial.json",{**record,"spec":spec,"slide_sha256":hashes,
                                       "first_review":{"parts":review.get("parts"),"worst":review.get("worst")},
                                       "models":[*record["models"],models.used[-1]]})
        revision.rename(dest)
    return dest


def assemble(root, account, channel, models, seen, attempt):
    if not re.fullmatch(r"[a-z0-9_.]+",account) or account in (".",".."):
        raise ValueError("Invalid channel")
    pending_root=(root/"cloud_state/editor/pending").resolve()
    pending=pending_root/account
    if pending.resolve().parent!=pending_root or pending.is_symlink():
        raise ValueError("Invalid pending review directory")
    resumed=pending.is_dir()
    if not resumed:
        prepare(root,account,channel,models,seen,attempt,pending)
    version=pending/"revised" if (pending/"revised/editorial.json").exists() else pending
    try:
        while True:
            record=read(version/"editorial.json",{})
            spec,evidence,originals=record["spec"],record["sources"],record["photos"]
            if record.get("pilot_reference"):
                channel={**channel,"examples":{"historical_examples":[record["pilot_reference"]]}}
            slides=sorted((version/"slides").glob("*.jpg"))
            hashes=[hashlib.sha256(p.read_bytes()).hexdigest() for p in slides]
            attempt.update(title=spec["title"],topic=spec["topic"],resumed_qa=resumed,copy_revised=version!=pending)
            if len(slides)!=len(spec["cards"])+1 or hashes!=record["slide_sha256"]:
                raise Rejected("Stored slides changed since rendering")
            review=models.ask("critic",editorial.critic_prompt(account,channel,spec,evidence,originals),slides)
            try:
                score=editorial.grade(editorial.bind_proofs(review,evidence),evidence,channel["floor"])
                break
            except Rejected as failure:
                attempt["revised_review" if version!=pending else "first_review"]={
                    "reason":str(failure)[:360],"parts":review.get("parts"),"worst":str(review.get("worst",""))[:280],
                    "blocking":(review.get("blocking") or [])[:3],"cover":spec["cards"][0]["text"],
                    "payoff":spec["cards"][-1]["text"]}
                checks=review.get("checks") or {}
                if (version!=pending or not (pending/"photos").is_dir() or
                        any(checks.get(k) is not True for k in ("safe","images_match","niche_fit","readable"))):
                    raise
                version=revise_copy(root,pending,account,channel,models,record,review)
    except Rejected:
        shutil.rmtree(pending)
        raise
    stamp=now()
    short=hashlib.sha256((account+"|"+editorial.words(spec["topic"])).encode()).hexdigest()[:12]
    slug=f"cloud-{stamp:%Y%m%d}-{short}"
    parent=root/"cloud_state/posts"/account
    parent.mkdir(parents=True,exist_ok=True)
    folder=parent/slug
    if folder.exists():
        raise Rejected("Post already exists")
    images=[f"slides/{p.name}" for p in slides]
    cover=spec["cards"][0]["text"]
    manifest={"id":slug,"account":account,"title":cover,"cover":cover,"topic":spec["topic"],
              "created_at":stamp.isoformat(timespec="seconds"),"caption":spec["caption"],"slides":images,
              "slide_sha256":hashes,"score":score,"status":"ready","requires_approval":True,
              "sources":list(dict.fromkeys(p["url"] for p in review["proofs"]))}
    digest=hashlib.sha256(json.dumps([manifest["caption"],images,hashes],ensure_ascii=False,
                                     separators=(",",":")).encode()).hexdigest()
    save(version/"critic.json",{**review,"score":score,"raw_score":score,"review_stage":"finished_carousel",
                               "verdict":"ready","model":models.used[-1]["model"],"content_sha256":digest})
    save(version/"editorial.json",{**record,"models":record["models"]+[models.used[-1]]})
    save(version/"publish.json",manifest)
    if version==pending and (pending/"photos").is_dir():
        shutil.rmtree(pending/"photos")
    version.rename(folder)
    if version!=pending:
        shutil.rmtree(pending)
    return slug


def run(args):
    root=args.root.resolve()
    directory=root/"cloud_state/editor"
    directory.mkdir(parents=True,exist_ok=True)
    path=directory/"ledger.json"
    channels=read(HERE/"channels.json",{})
    if args.account:
        if args.account not in channels:
            raise SystemExit("Unknown channel")
        channels={args.account:channels[args.account]}
    else:
        channels={k:v for k,v in channels.items() if v["auto"]}
    with lock(root/".cloud-editor.lock"):
        if args.probe:
            model=Models(directory)
            reply=model.ask("probe",'Return JSON {"ok":true}.')
            if reply.get("ok") is not True:
                raise Rejected("Model probe failed")
            results=media.search("NASA Apollo 11 lunar module archive","search").get("organic",[])
            if not results:
                raise Unavailable("Search probe returned no organic result")
            print(json.dumps({"model":model.used[-1]["model"],"search_results":len(results)}))
            return 0
        ledger=read(path,{"attempts":[],"last_attempt":{}})
        today=now().date().isoformat()
        ledger["attempts"]=[r for r in ledger["attempts"] if r["at"][:10]>=(now()-timedelta(days=31)).date().isoformat()]
        inventories={k:inventory(root,k) for k in channels}
        if args.status:
            print(json.dumps({k:sum(r.get("status") in ACTIVE for r in rows) for k,rows in inventories.items()}))
            return 0
        completed=0
        measured=read(root/"cloud_state/metrics/checkpoints.json",[])
        assignment=read(HERE/"directed.json",{})
        for _ in range(args.limit):
            if sum(r["at"].startswith(today) for r in ledger["attempts"])>=args.daily_cap:
                print("Daily attempt limit reached")
                break
            pending={a:channels[a] for a in channels if (directory/"pending"/a/"editorial.json").is_file()}
            use_brief=bool(assignment) and directed.can_assign(assignment,ledger,channels,inventories,args.target,now().isoformat()) and assignment["account"] not in pending
            account=assignment["account"] if use_brief else (choose(pending,inventories,ledger,args.target) or choose(channels,inventories,ledger,args.target))
            if not account:
                print("Reviewed stock target reached")
                break
            prior=[r for r in ledger["attempts"] if r["account"]==account]
            seen=seen_titles(channels[account],inventories[account],prior)
            attempt={"at":now().isoformat(timespec="seconds"),"account":account,"result":"started"}
            if use_brief:
                attempt["pilot_id"]=assignment["id"]
                reservations=ledger.setdefault("directed_attempts",{})
                if assignment["id"] in reservations:
                    attempt["technical_recovery"]=True
                reservations.setdefault(assignment["id"],attempt["at"])
            ledger["attempts"].append(attempt)
            ledger["last_attempt"][account]=time.time()
            save(path,ledger)
            models=Models(directory)
            try:
                enriched=current_context(channels[account],account,inventories[account],measured)
                slug=assemble(root,account,enriched,models,seen,attempt)
            except Rejected as err:
                attempt.update(result="quality_rejected",reason=str(err)[:420])
            except Unavailable as err:
                attempt.update(result="provider_unavailable",reason=str(err)[:420])
            else:
                attempt.update(result="ready",slug=slug)
                inventories[account]=inventory(root,account)
                completed+=1
            finally:
                attempt["models"]=models.used
                save(path,ledger)
            print(json.dumps(attempt,ensure_ascii=True),flush=True)
            if attempt["result"]=="provider_unavailable":
                return 30
        print(json.dumps({"ready_this_run":completed}))
        return 0


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root",type=Path,default=Path("."))
    cli.add_argument("--account")
    cli.add_argument("--limit",type=int,choices=range(1,15),default=1)
    cli.add_argument("--daily-cap",type=int,choices=range(1,41),default=DAILY_ATTEMPT_CAP)
    cli.add_argument("--target",type=int,choices=range(1,11),default=10)
    group=cli.add_mutually_exclusive_group()
    group.add_argument("--probe",action="store_true")
    group.add_argument("--status",action="store_true")
    try:
        return run(cli.parse_args())
    except Unavailable as err:
        print("Provider unavailable: "+str(err))
        return 30


if __name__ == "__main__":
    raise SystemExit(main())

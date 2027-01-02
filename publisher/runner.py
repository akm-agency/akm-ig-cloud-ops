"""Publish cloud-owned feed images only, after a version-bound editor decision in Radar."""
import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import quality_gate as qa
from meta import Failure, Meta, signed_slides
from pult import install_ui, serialized, supplement
from transport import Radar, checkpoint, get_key


MSK = timezone(timedelta(hours=3))
GRACE = timedelta(minutes=59)
UNRESOLVED = "Meta проверяет отправку. Повторная публикация заблокирована"
STATUSES = {"approved": "approved", "reject": "rejected", "rework": "rework",
            "unapprove": "ready", "rescue": "ready", "uploaded": "published"}


def now():
    return datetime.now(timezone.utc)


def timestamp(s):
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=MSK)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


class Job:
    def __init__(self, root, path):
        self.root = root
        self.path = path
        self.doc = doc = read(path)
        self.folder = path.parent
        review = (self.folder / "critic.json")
        details = read(review) if review.exists() else {}
        self.critic = {k: details[k] for k in ("parts", "best", "worst", "fixes", "verdict") if k in details}
        self.file = self.folder / "delivery.json"
        self.state = read(self.file) if self.file.exists() else {}
        name, slug = self.folder.parent.name, self.folder.name
        if (doc.get("account") != name or doc.get("id") != slug or
                not re.fullmatch(r"[a-z0-9_.]+", name) or not re.fullmatch(r"cloud-[a-z0-9-]+", slug)
                or doc.get("requires_approval") is not True or doc.get("status") != "ready"
                or doc.get("kind", "carousel") not in {"image", "carousel", "feed"}
                or any(doc.get(k) for k in ("reel_deadline", "reel_container_id", "telegram_message_id", "story"))
                or not isinstance(doc.get("caption"), str) or not 0 < len(doc["caption"].strip()) <= 2200
                or type(doc.get("score")) not in {float, int} or not 7 <= doc["score"] <= 10):
            raise ValueError("Invalid cloud feed post manifest")
        timestamp(doc["created_at"])
        paths = doc.get("slides")
        if (not isinstance(paths, list) or not 1 <= len(paths) <= 10 or len(set(paths)) != len(paths)
                or not all(re.fullmatch(r"slides/[0-9]{2}\.jpg", s) for s in paths)):
            raise ValueError("Invalid slide list")
        self.slides = [self.folder / s for s in paths]
        self.hashes = []
        for slide in self.slides:
            if slide.resolve() != slide or not slide.is_file():
                raise ValueError("Missing or redirected slide")
            data = slide.read_bytes()
            if not (data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")):
                raise ValueError("Declared slide is not a JPEG")
            self.hashes.append(hashlib.sha256(data).hexdigest())
        if doc.get("slide_sha256") is not None and doc["slide_sha256"] != self.hashes:
            raise ValueError("Rendered slides differ from the frozen editorial review")
        self.key = f"{name}__{slug}"
        self.version = hashlib.sha256(serialized([doc, self.hashes])).hexdigest()

    def save(self, state):
        if self.state == state:
            return
        self.state = {**state, "updated": now().isoformat()}
        checkpoint(self.root, self.file, self.state)


def decision(job, maps):
    d = maps["decisions"].get(job.key) or {}
    edit = maps["edits"].get(job.key) or {}
    caption = edit.get("caption") or job.doc["caption"]
    outcome = {"status": "ready", "caption": caption}
    if not d:
        return outcome
    action = d.get("decision")
    if action not in STATUSES or not d.get("at"):
        return outcome
    outcome.update(status=STATUSES[action], decision_at=d["at"], comment=d.get("comment", ""),
                   by=d.get("by"), slot=d.get("slot"))
    if action == "uploaded":
        outcome.update(manual_upload=True, published_at=d.get("uploaded_at") or d["at"])
    elif action == "approved":
        slot = d.get("slot") or ""
        valid = (bool(str(d.get("by") or "").strip()) and d["by"] != "auto"
                 and d.get("cloud_version") == job.version
                 and 0 < len(caption.strip()) <= 2200
                 and (not edit or edit.get("by") and d.get("cloud_edit_at") == edit.get("at")
                      and timestamp(edit["at"]) <= timestamp(d["at"]))
                 and re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d", slot))
        if (not valid or timestamp(d["at"]) < timestamp(job.doc["created_at"]) or
                timestamp(d["at"]) > timestamp(slot) + timedelta(minutes=1)):
            outcome.update(status="ready", slot=None, notice="Проверьте подпись и выберите будущий слот заново")
    return outcome


def eligible(job, maps, at):
    desired = decision(job, maps)
    if desired["status"] != "approved":
        return False
    slot = timestamp(desired["slot"])
    return slot <= at <= slot + GRACE and not slot_collision(job, desired["slot"], maps)


def slot_collision(job, slot, maps):
    return any(k != job.key and k.startswith(job.doc["account"] + "__") and d.get("slot") == slot
               and d.get("decision") in {"approved", "uploaded"} for k, d in maps["decisions"].items())


def matches(rows, caption):
    return [r for r in rows if r.get("media_type") in {"CAROUSEL_ALBUM", "IMAGE"}
            and r.get("media_product_type", "FEED") == "FEED" and
            (r.get("caption") or "").strip() == caption.strip()]


def reconcile(job, meta):
    state = job.state.copy()
    attempt = state["attempt"]
    cid = attempt["container"]
    if state.get("media_id"):
        row = meta.get(str(state["media_id"]), fields="id,permalink,timestamp")
        job.save({**state, "status":"published", "notice":None,
                  "permalink":row["permalink"], "published_at":row["timestamp"]})
        return
    try:
        status = meta.status(cid)
    except Failure:
        status = None
    rows = matches(meta.recent(), attempt["caption"])
    found = [row for row in rows if timestamp(row["timestamp"]) >= timestamp(attempt["at"]) - timedelta(minutes=2)]
    if status == "PUBLISHED" or len(found) == 1:
        state.update(status="published", notice=None)
        row = found[0] if len(found) == 1 else {}
        state.update(media_id=row.get("id") or state.get("media_id"),
                     permalink=row.get("permalink") or state.get("permalink"),
                     published_at=row.get("timestamp") or state.get("published_at") or attempt["at"])
        job.save(state)
        return
    # A lost response may mean the platform accepted the write. PUBLISHED or an
    # unambiguous matching feed item closes the intent without another write.
    if status is None:
        raise Failure("Container status unavailable; no verified matching feed publication")
    notice = UNRESOLVED if status not in {"ERROR", "EXPIRED"} else "Контейнер Meta истёк или отклонён. Нужна сверка"
    job.save({**state, "notice": notice})
    return status if not rows else None


def review_ok(job, caption):
    try:
        hashes = qa.frame_hashes(job.slides)
        if hashes != job.hashes:
            raise qa.Rejected("QC: карточки изменились после загрузки задания")
        qa.require(job.doc["account"],caption,hashes,identity=["panel",job.key])
        return True
    except (qa.Rejected,OSError) as exc:
        notice = str(exc) if isinstance(exc, qa.Rejected) else "QC: слайд недоступен"
        job.save({**job.state, "notice":notice, **({} if job.state.get("attempt") else {"status":"rework"})})
        return False


def tick_job(job, radar, accounts, at, peer_jobs=(), maps=None):
    old = job.state
    name = job.doc["account"]
    if old.get("status") == "published" and (old.get("permalink") or old.get("manual_upload")):
        return
    if old.get("attempt"):
        if name in accounts:
            meta = Meta(accounts[name])
            attempt = old["attempt"]
            result = reconcile(job, meta)
            fresh = radar.inbox() if result == "FINISHED" else None
            # Retry ONLY the same single-use container, with the same editor,
            # reviewed slides, caption and slot. A canceled or expired job never retries.
            if (fresh and at - timestamp(attempt.get("retried_at", attempt["at"])) >= timedelta(minutes=10)
                    and attempt.get("retries", 0) < 2 and eligible(job, fresh, at)
                    and attempt["version"] == job.version
                    and decision(job, fresh)["decision_at"] == attempt["decision_at"]
                    and decision(job, fresh)["caption"] == attempt["caption"]):
                if not review_ok(job, attempt["caption"]):
                    return
                job.save({**job.state, "attempt":{**attempt, "retried_at":now().isoformat(),
                                                   "retries":attempt.get("retries", 0) + 1}})
                fresh = radar.inbox()
                if eligible(job, fresh, now()) and decision(job, fresh)["decision_at"] == attempt["decision_at"]:
                    if decision(job, fresh)["caption"] != attempt["caption"] or not review_ok(job,attempt["caption"]):
                        return
                    mid = meta.publish(attempt["container"])
                    job.save({**job.state, "status":"published", "media_id":mid,
                              "published_at":now().isoformat(), "notice":None})
                    reconcile(job, meta)
        return
    maps = maps or radar.inbox()
    desired = decision(job, maps)
    state = {**old, **desired}
    if "notice" not in desired:
        state.pop("notice", None)
    if desired["status"] != "approved" or name not in accounts:
        job.save(state)
        return
    slot = timestamp(state["slot"])
    if at > slot + GRACE:
        job.save({**state, "status": "ready", "slot": None, "notice": "Слот пропущен. Выберите новый"})
        return
    if slot_collision(job, state["slot"], maps):
        job.save({**state, "status": "ready", "slot": None, "notice": "Слот занят другим постом. Выберите новый"})
        return
    job.save(state)
    if at < slot:
        return
    defaults = read(Path(__file__).with_name("daily_limits.json"))
    override = (maps.get("slotcfg", {}).get(name) or {}).get("max_per_day")
    limit = override if type(override) is int and override > 0 else defaults.get(name, 2)
    publications = 0
    for peer in peer_jobs:
        if peer.key == job.key or peer.doc["account"] != name:
            continue
        attempt = peer.state.get("attempt") or {}
        recent = peer.state.get("published_at")
        if attempt and not recent and abs(at - timestamp(attempt["at"])) < timedelta(hours=3):
            job.save({**job.state, "notice": "Ожидается подтверждение предыдущей отправки этого аккаунта"})
            return
        if recent and abs(at - timestamp(recent)) < timedelta(hours=3):
            job.save({**job.state, "notice": "С момента предыдущей публикации ещё не прошло три часа"})
            return
        if recent and timestamp(recent).astimezone(MSK).date() == at.astimezone(MSK).date():
            publications += 1
    if publications >= limit:
        job.save({**job.state, "notice":"Достигнут суточный лимит публикаций аккаунта"})
        return
    if not review_ok(job,state["caption"]):
        return
    meta = Meta(accounts[name])
    meta.verify_account()
    if matches(meta.recent(), state["caption"]):
        job.save({**job.state, "notice": "В ленте уже есть пост с такой подписью. Проверьте выход"})
        return
    cid = meta.prepare(signed_slides(job.root, job), state["caption"])
    # Fresh approval/caption/slot read, after image processing and just before posting.
    fresh = radar.inbox()
    if decision(job, fresh) != desired or not eligible(job, fresh, now()):
        return
    attempt = {"container": cid, "at": now().isoformat(), "caption": state["caption"],
               "decision_at": state["decision_at"], "version": job.version}
    job.save({**job.state, "attempt": attempt, "notice": UNRESOLVED})
    fresh = radar.inbox()
    if decision(job, fresh) != desired or not eligible(job, fresh, now()):
        # media_publish has never been called; this process can safely release the claim.
        rest = dict(job.state)
        rest.pop("attempt")
        rest.pop("notice", None)
        job.save({**rest, **decision(job, fresh)})
        return
    if not review_ok(job,state["caption"]):
        return
    mid = meta.publish(cid)
    job.save({**job.state, "status": "published", "media_id": mid,
              "published_at": now().isoformat(), "notice": None})
    reconcile(job, meta)


def main(radar_factory=Radar, ensure_ui=install_ui, update_panel=supplement):
    parser = argparse.ArgumentParser()
    parser.add_argument("--radar", type=Path, required=True)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--install-ui", action="store_true", help="Ensure live pult integration only")
    parser.add_argument("--check-only", action="store_true", help="Read state and decisions, no cloud/IG writes")
    parser.add_argument("--panel-only", action="store_true", help="Refresh the encrypted review panel only")
    args = parser.parse_args()
    root = args.root.resolve()
    radar = radar_factory(args.radar, None if args.install_ui else get_key())
    if args.install_ui:
        if args.check_only:
            raise ValueError("Choose either --install-ui or --check-only")
        ensure_ui(radar)
        print("Cloud panel loader installed/verified")
        return
    raw = json.loads(os.environ["META_ACCOUNTS_JSON"])
    accounts = {a["username"].lower(): a for a in raw if a.get("ig_id") and a.get("token")}
    jobs = [Job(root, p) for p in sorted((root / "cloud_state/posts").glob("*/cloud-*/publish.json"))]
    maps = radar.inbox()
    print(f"Cloud feed posts {len(jobs)}, approved {sum(decision(j,maps)['status']=='approved' for j in jobs)}, Meta accounts {len(accounts)}")
    if args.check_only:
        return
    errors = 0
    if not args.panel_only:
        for job in jobs:
            try:
                tick_job(job, radar, accounts, now(), jobs, maps)
            except Failure as exc:
                errors += 1
                print(f"{job.key}: {exc}", file=sys.stderr)
    update_panel(radar, jobs, accounts)
    ensure_ui(radar)
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

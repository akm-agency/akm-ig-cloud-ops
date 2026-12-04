"""Reserve never-transferred, critic-passed local work for the cloud approval queue."""
import argparse
from contextlib import nullcontext
import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path


def import_one(batch, row, root, reserve):
    if not row.get("post"):
        return False
    if row["status"] not in {"ready", "cloud_reserved", "incomplete"}:
        return False
    src = (batch.HERE / row["post"]).resolve()
    if src.parent.parent != (batch.HERE / "posts").resolve() or src.parent.name != row["account"]:
        raise ValueError("Unexpected legacy project path")
    # send() writes this manifest before connecting to the remote server. A network
    # timeout with unknown outcome must never turn into a second cloud-owned job.
    if (batch.LOGS / f"transfer-{row['id']}.json").exists():
        return False
    s = batch.read(src / "state.json")
    if not s or row["status"] == "incomplete" and s.get("status") != "cloud_reserved":
        return False
    post = batch.read(src / "post.json")
    review = batch.read(src / "critic.json")
    digest = s.get("batch_review_digest")
    if not digest or digest != batch.digest(src) or digest != review.get("review_digest"):
        return False
    slug = f"cloud-stock-{digest[:20]}"
    if s.get("status") == "cloud_reserved":
        if s.get("cloud_owner") != slug:
            raise ValueError("Unknown stock reservation")
    elif not batch.ready(src, row["id"], row["account"]):
        return False
    if not reserve:
        return True
    destination = root / "cloud_state/posts" / row["account"] / slug
    files = sorted((src / "out").glob("*.jpg"))
    hashes = [hashlib.sha256(f.read_bytes()).hexdigest() for f in files]
    # Idempotent across process and machine failures. The old batch.ready() and
    # send() both require status=ready; its per-run OS lock is held by the caller.
    if s.get("status") != "cloud_reserved":
        batch.write(src / "state.json", {**s, "status": "cloud_reserved", "cloud_owner": slug})
    row.update(status="cloud_reserved", cloud_owner=slug)
    if destination.exists():
        doc = batch.read(destination / "publish.json")
        if doc.get("slide_sha256") != hashes or doc.get("origin_digest") != digest:
            raise ValueError("Conflicting cloud copy of reserved stock")
        return True
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".import-") as tmp:
        stage = Path(tmp) / "job"
        (stage / "slides").mkdir(parents=True)
        paths = []
        for i, old in enumerate(files, 1):
            rel = f"slides/{i:02}.jpg"
            shutil.copyfile(old, stage / rel)
            paths.append(rel)
        manifest = {"id": slug, "account": row["account"], "status": "ready", "requires_approval": True,
                    "title": post["cover_headline"], "caption": post["caption"], "score": s["score"],
                    "created_at": s["created_at"], "slides": paths, "slide_sha256": hashes,
                    "origin_digest": digest}
        batch.write(stage / "publish.json", manifest)
        batch.write(stage / "critic.json", {k: review[k] for k in (
            "score", "parts", "best", "worst", "fixes", "checks", "verdict", "by", "review_stage",
            "review_digest") if k in review})
        stage.rename(destination)
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True, help="Local ig_autopost working directory")
    parser.add_argument("--root", type=Path, required=True, help="Private ops checkout")
    parser.add_argument("--reserve", action="store_true", help="Transfer ownership and export ready stock")
    args = parser.parse_args()
    root = args.root.resolve()
    sys.path.insert(0, str(args.source.resolve() / "work/ig_1202_batch"))
    import batch
    if args.reserve and not (root / ".git").exists():
        raise ValueError("Private operations checkout required")
    with (batch.runner_lock() if args.reserve else nullcontext()):
        book = batch.read(batch.LEDGER)
        count = 0
        for row in book["attempts"]:
            if import_one(batch, row, root, args.reserve):
                count += 1
                if args.reserve:
                    batch.write(batch.LEDGER, book)
        print(("Reserved" if args.reserve else "Eligible"), count, "never-transferred reviewed projects")


if __name__ == "__main__":
    main()

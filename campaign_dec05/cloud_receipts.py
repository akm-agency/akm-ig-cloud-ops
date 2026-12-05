"""Refresh a single campaign's private report using the read-only Meta media endpoint."""
import datetime as dt
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

ROOT = Path.cwd().resolve()
sys.path.insert(0, str(ROOT / "publisher"))
from meta import Meta
from transport import checkpoint

DATE = "2026-12-05"
MSK = dt.timezone(dt.timedelta(hours=3))
FIELDS = "id,username,timestamp,permalink,media_type,media_product_type,caption,children.limit(20){id,media_type}"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def verified_receipt(meta, account, doc, delivery):
    mid = str(delivery["media_id"])
    if not mid.isdecimal():
        raise ValueError("Invalid media ID")
    proof = meta.get(mid, fields=FIELDS)
    children = proof["children"]["data"]
    published = dt.datetime.fromisoformat(proof["timestamp"]).astimezone(MSK)
    exact = [
        str(proof["id"]) == mid, proof["username"].lower() == account,
        proof["media_type"] == "CAROUSEL_ALBUM", proof["media_product_type"] == "FEED",
        proof["caption"].strip() == delivery["caption"].strip() == doc["caption"].strip(),
        urlsplit(proof["permalink"]).path.rstrip("/") == urlsplit(delivery["permalink"]).path.rstrip("/"),
        published.date().isoformat() == DATE, len(children) == len(doc["slides"]),
        all(row["media_type"] == "IMAGE" for row in children),
    ]
    if not all(exact):
        raise ValueError("Graph metadata and the approved carousel differ for " + account)
    return {"media_id":mid, "permalink":proof["permalink"], "timestamp":proof["timestamp"], "slides":len(children)}


def run():
    now = dt.datetime.now(MSK)
    if not dt.date.fromisoformat(DATE) <= now.date() <= dt.date.fromisoformat(DATE) + dt.timedelta(days=1):
        return
    ledger = read(ROOT / "cloud_state/review_inbox/decisions.json")
    report_path = ROOT / "cloud_state/campaigns/2026-12-05/feed-handoff.json"
    report = read(report_path)
    veto_file = report_path.with_name("post-publication-vetoes.json")
    vetoes = read(veto_file) if veto_file.is_file() else {}
    accounts = set(report["owned_accounts"])
    keys = {r["username"].lower():r for r in json.loads(os.environ["META_ACCOUNTS_JSON"])}
    before = dict(report["versions"])
    updated = dict(before)
    for key, decision in ledger.items():
        if decision.get("decision") != "approved" or not (decision.get("slot") or "").startswith(DATE + " "):
            continue
        existing = before.get(key,{})
        if not (decision.get("campaign") == "feed-" + DATE or existing.get("cloud_version") == decision.get("cloud_version") and key in before):
            continue
        account, slug = key.split("__",1)
        if account not in accounts or Path(slug).name != slug:
            raise ValueError("Campaign account or post outside scope")
        folder = ROOT / "cloud_state/posts" / account / slug
        receipt = folder / "delivery.json"
        delivery = read(receipt) if receipt.is_file() else {}
        compact = {k:delivery[k] for k in ("status","notice") if delivery.get(k)}
        prior = existing.get("graph_receipt",{})
        row = {"slot":decision["slot"],"cloud_version":decision["cloud_version"],"delivery":compact,"folder":folder.relative_to(ROOT).as_posix()}
        if delivery.get("status") == "published" and delivery.get("media_id") and delivery.get("permalink"):
            if (not prior or str(delivery["media_id"]) != prior.get("media_id") or
                    delivery["permalink"] != prior.get("permalink") or row["cloud_version"] != existing.get("cloud_version")):
                prior = verified_receipt(Meta(keys[account]),account,read(folder/"publish.json"),delivery)
            compact.update(media_id=prior["media_id"],permalink=prior["permalink"],published_at=delivery["published_at"])
            row["graph_receipt"] = prior
        elif existing.get("graph_receipt"):
            raise RuntimeError("Published receipt disappeared from the delivery ledger: " + key)
        updated[key] = row
    for key,veto in vetoes.items():
        if key in updated:
            row=dict(updated[key])
            row["editorial_status"] = veto["status"]
            row["counts_toward_editorial_target"] = False
            updated[key] = row
    counts = {
        "confirmed_publications":sum(bool(row.get("graph_receipt")) for row in updated.values()),
        "confirmed_qualified":sum(bool(row.get("graph_receipt")) and key not in vetoes for key,row in updated.items()),
        "published_with_material_error":sum(bool(updated.get(key,{}).get("graph_receipt")) for key in vetoes),
    }
    if updated != before or report.get("editorial_counts") != counts or report.get("post_publication_vetoes") != vetoes:
        report["versions"] = updated
        report["editorial_counts"] = counts
        report["post_publication_vetoes"] = vetoes
        report["as_of"] = dt.datetime.now(dt.timezone.utc).isoformat()
        checkpoint(ROOT,report_path,report)
    print("Verified against Meta:",sum("graph_receipt" in row for row in updated.values()),flush=True)


if __name__ == "__main__":
    run()

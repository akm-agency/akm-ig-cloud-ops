"""Hosted equivalent of meta_hourly.py. Only actual Graph observations enter the archive."""
import argparse
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import sys

from checkpoints import checkpoints, qualifying
from meta_reader import Reader, Stop, accounts_from_env
from publication_metrics import Store


UTC = timezone.utc
BASE_INSIGHTS = "reach,saved,shares,views"
FIELDS = "id,caption,timestamp,permalink,media_type,media_product_type,like_count,comments_count"
AD = re.compile(r"crownri|promo code|wedding cakes", re.I)
SHORTCODE = re.compile(r"/(?:p|reel|tv)/([A-Za-z0-9_-]+)")
COUNTERS = {"views", "reach", "likes", "comments", "saves", "shares", "follows"}


def clock():
    return datetime.now(UTC)


def stamp(value):
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return at if at.tzinfo else None
    except ValueError:
        return None


def counters(response):
    result = {}
    for item in response.get("data", []):
        values = item.get("values") or [{}]
        value = values[0].get("value")
        name = "saves" if item.get("name") == "saved" else item.get("name")
        if name in COUNTERS and type(value) in (int, float) and math.isfinite(value):
            result[name] = value
    return result


def collect(api, accounts, store, report, now=clock):
    since = stamp(report["started"]) - timedelta(days=7, hours=1)
    pending = []
    for own in accounts:
        account, token = own["username"], own["token"]
        stats = report["accounts"][account] = dict(posts=0, reach=0, follows=0)
        params = dict(fields=FIELDS + ",insights.metric(" + BASE_INSIGHTS + ")", limit=50, since=int(since.timestamp()))
        seen, cursors = set(), set()
        while True:
            page = api.get(own["ig_id"] + "/media", token, **params)
            if page.get("error") in (10, 100, 200) and params["fields"] != FIELDS:
                params["fields"] = FIELDS
                continue
            if "error" in page:
                report["errors"].append(dict(account=account, stage="media", code=page["error"]))
                break
            observed = now()
            data = page.get("data")
            if not isinstance(data, list):
                report["errors"].append(dict(account=account, stage="media", code="missing_data"))
                break
            timestamps = []
            for item in data:
                published = stamp(item.get("timestamp"))
                timestamps.append(published)
                match = SHORTCODE.search(item.get("permalink") or "")
                if not match or not published or not since <= published <= observed:
                    continue
                code = match[1]
                product = item.get("media_product_type")
                if code in seen or product == "STORY":
                    continue
                seen.add(code)
                stats["posts"] += 1
                media_id = str(item.get("id") or "")
                metadata = dict(product=product, media_type=item.get("media_type"), ad=bool(AD.search(item.get("caption") or "")))
                values = counters(item.get("insights") or {})
                for name, field in (("likes", "like_count"), ("comments", "comments_count")):
                    if type(item.get(field)) is int:
                        values[name] = item[field]
                if values:
                    store.save(account, code, published, observed, values, source="cloud_meta", metadata=metadata)
                if "reach" in values:
                    stats["reach"] += 1
                if re.fullmatch("[0-9]+", media_id):
                    needed = []
                    if "reach" not in values:
                        needed.append(BASE_INSIGHTS)
                    if product == "FEED":
                        needed.append("follows")
                    pending.extend((own, code, media_id, published, metadata, metric) for metric in needed)
            paging = page.get("paging") or {}
            if not data or not paging.get("next") or all(t and t < since for t in timestamps):
                break
            after = (paging.get("cursors") or {}).get("after")
            if not after or after in cursors:
                report["errors"].append(dict(account=account, stage="pagination", code="missing_or_repeated_cursor"))
                break
            cursors.add(after)
            params["after"] = after

    # All connected channels receive the basic measurement before follow attribution.
    for own, code, media_id, published, metadata, metric in pending:
        account = own["username"]
        response = api.get(media_id + "/insights", own["token"], metric=metric)
        observed = now()
        if "error" in response:
            report["errors"].append(dict(account=account, stage="insights", metric=metric, media=code, code=response["error"]))
            continue
        values = counters(response)
        if metric == BASE_INSIGHTS and "reach" not in values:
            report["errors"].append(dict(account=account, stage="insights", metric=metric, media=code, code="no_reach"))
        source = "cloud_meta_follows" if metric == "follows" else "cloud_meta"
        if values:
            store.save(account, code, published, observed, values, source=source, metadata=metadata)
        for name in ("reach", "follows"):
            if name in values:
                report["accounts"][account][name] += 1


def save_file(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_bytes(payload)
    temp.replace(path)


def json_bytes(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def archive(state, store):
    """Partition once. Checkpoint candidates can be read without scanning unrelated hours."""
    buckets = defaultdict(list)
    for row in store.db.execute("SELECT * FROM publication_observations ORDER BY observed_at, account, code, source"):
        snapshot = Store._snapshot(row)
        folder = "checkpoint_samples" if qualifying(snapshot) else "observations"
        buckets[(folder, snapshot["observed_at"][:10])].append(json_bytes(snapshot))
    files = []
    for (folder, day), records in sorted(buckets.items()):
        payload = b"\n".join(records) + b"\n"
        suffix = hashlib.sha256(payload).hexdigest()[:32]
        path = Path(folder, day, suffix + ".jsonl.gz")
        if not (state / path).exists():
            save_file(state / path, gzip.compress(payload, mtime=0))
        files.append(path.as_posix())
    return files


def recent_samples(state, now):
    folder = state / "checkpoint_samples"
    # Matches the desktop's 8-day reporting window plus 30-day baseline.
    for offset in range(39):
        day = (now - timedelta(days=offset)).date().isoformat()
        for path in sorted((folder / day).glob("*.jsonl.gz")):
            with gzip.open(path, "rt", encoding="utf-8") as file:
                yield from (json.loads(line) for line in file)


def save_checkpoints(state, now):
    save_file(state / "checkpoints.json", json_bytes(checkpoints(recent_samples(state, now), now)) + b"\n")


def seed_laptop(path, state):
    """Carry over only the desktop's own exact hourly counters, without comments or captions."""
    if not path.is_file():
        raise ValueError("missing_laptop_database")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source, closing(Store(":memory:")) as store:
        source.row_factory = sqlite3.Row
        rows = source.execute("""SELECT * FROM publication_observations
            WHERE source IN ('laptop_meta','laptop_meta_follows') ORDER BY observed_at""")
        for row in rows:
            original = json.loads(row["metadata"])
            meta = {name: original.get(name) for name in ("product", "media_type", "ad")}
            values = {k:v for k,v in json.loads(row["metrics"]).items() if k in COUNTERS}
            if values:
                store.save(row["account"], row["code"], row["published_at"], row["observed_at"], values,
                           source=row["source"], metadata=meta)
        files = archive(state, store)
        count = store.db.execute("SELECT COUNT(*) FROM publication_observations").fetchone()[0]
    save_checkpoints(state, clock())
    return {"seeded": count, "files": files}


def run(state):
    started = clock()
    report = {"started": started.isoformat(), "accounts": {}, "errors": []}
    with closing(Store(":memory:")) as store:
        try:
            accounts = accounts_from_env()
            api = Reader()
            report["route_country"] = api.country
            try:
                collect(api, accounts, store, report)
            finally:
                report.update(calls=api.calls, usage_pct=api.usage)
        except Stop as exc:
            report["stopped"] = str(exc)
        except ValueError as exc:
            # Only log enumerated configuration codes, never unsanitized responses or credentials.
            report["stopped"] = str(exc) if str(exc) in {
                "invalid_META_ACCOUNTS_JSON", "empty_or_invalid_META_ACCOUNTS_JSON", "invalid_account_record",
                "invalid_account_credentials", "duplicate_account_username", "invalid_META_GRAPH_VERSION",
            } else "invalid_input"
        report["files"] = archive(state, store)
    now = clock()
    report["finished"] = now.isoformat()
    save_checkpoints(state, now)
    save_file(state / "latest.json", json_bytes(report) + b"\n")
    print(json.dumps(report, ensure_ascii=False))
    return int(bool(report.get("stopped") or report["errors"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=Path("cloud_state/metrics"))
    parser.add_argument("--seed-laptop", type=Path, help="Import hourly rows from a read-only publication_monitor.sqlite and exit")
    args = parser.parse_args()
    if args.seed_laptop:
        print(json.dumps(seed_laptop(args.seed_laptop, args.state_dir)))
    else:
        sys.exit(run(args.state_dir))

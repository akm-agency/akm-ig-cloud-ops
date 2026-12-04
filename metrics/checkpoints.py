"""Same-age medians based on real samples, adapted from meta_hourly.checkpoints."""
from collections import defaultdict
from datetime import datetime
from statistics import median


COUNTERS = ("views", "reach", "likes", "comments", "saves", "shares", "follows")


def qualifying(s):
    meta = s["metadata"]
    return (meta.get("product") in ("FEED", "REELS") and meta.get("media_type")
            and not meta.get("ad") and meta.get("timestamp_precision") != "hour_bucket"
            and any(abs(s["age_hours"] - hour) <= 1 for hour in (24, 72)))


def checkpoints(samples, now):
    cutoff = now.timestamp()
    observations = defaultdict(list)
    for row in samples:
        if not qualifying(row):
            continue
        observed = datetime.fromisoformat(row["observed_at"]).timestamp()
        published = datetime.fromisoformat(row["published_at"]).timestamp()
        if published < cutoff - 38 * 86400 or observed > cutoff:
            continue
        meta = row["metadata"]
        hour = 24 if abs(row["age_hours"] - 24) <= 1 else 72
        key = (row["account"], meta["product"], meta["media_type"], hour, row["code"], published)
        observations[key].append((observed, row["metrics"]))
    groups = defaultdict(list)
    for (account, product, kind, hour, code, published), rows in observations.items():
        elapsed = published + hour * 3600
        base = min((at for at, metrics in rows if "reach" in metrics),
                   key=lambda at: (abs(at - elapsed), at), default=None)
        if base is None:
            continue
        # Separate FEED attribution calls and fallback base reads may be a few minutes apart.
        neighbors = sorted((r for r in rows if abs(r[0] - base) <= 600), key=lambda r: (abs(r[0] - base), r[0]))
        values = {}
        last = base
        for at, metrics in neighbors:
            for name in COUNTERS:
                if name in metrics and name not in values:
                    values[name] = metrics[name]
                    last = max(last, at)
        reach = values["reach"]
        for name in ("shares", "follows"):
            values[name + "_per_1000"] = 1000 * values[name] / reach if name in values and reach else None
        groups[account, product, kind, hour].append((published, code, last, values))

    results = []
    for (account, product, kind, hour), posts in groups.items():
        for published, code, at, values in posts:
            if cutoff - published > 8 * 86400:
                continue
            prior = [p[3] for p in posts if published - 30 * 86400 <= p[0] < published and p[2] <= at]
            benchmarks = {}
            for name in (*COUNTERS, "shares_per_1000", "follows_per_1000"):
                value = values.get(name)
                peers = [p[name] for p in prior if p.get(name) is not None]
                typical = median(peers) if len(peers) >= 5 else None
                benchmarks[name] = {"value": round(value, 3) if value is not None else None,
                                    "n": len(peers), "median": round(typical, 3) if typical is not None else None,
                                    "ratio": round(value / typical, 3) if value is not None and typical else None}
            results.append(dict(account=account, product=product, format=kind, hour=hour, code=code,
                                age_hours=round((at - published) / 3600, 2),
                                shares=values.get("shares"), follows=values.get("follows"), benchmarks=benchmarks))
    return sorted(results, key=lambda r: (r["account"], r["code"], r["hour"]))

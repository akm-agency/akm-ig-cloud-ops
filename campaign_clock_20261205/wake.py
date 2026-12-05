"""Wake the December 5 publishers if GitHub's ordinary schedules are late."""
import datetime as dt
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

UTC = dt.timezone.utc
FIRST = dt.datetime(2026, 12, 4, 23, tzinfo=UTC)
AD_END = dt.datetime(2026, 12, 5, 12, tzinfo=UTC)
END = dt.datetime(2026, 12, 5, 21, tzinfo=UTC)  # The feed publisher closes at midnight Moscow time.
SLOTS = [FIRST + dt.timedelta(minutes=105 * i) for i in range(8)]
SELF = "dec05-release-clock.yml"
AD = "ad-release-20261205.yml"
FEED = "feed-dec05-release.yml"
EDITOR = "dec05-editor.yml"
ROOT = "https://api.github.com/repos/" + os.environ["GITHUB_REPOSITORY"] + "/actions/workflows/"


def api(name, suffix, data=None):
    headers = {"Authorization": "Bearer " + os.environ["GH_TOKEN"], "Accept": "application/vnd.github+json"}
    body = None if data is None else json.dumps(data).encode()
    if body:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(ROOT + name + suffix, data=body, headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=12) as response:
                result = response.read()
                return json.loads(result) if result else {}
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt == 2:
                raise
            time.sleep(2 + 2 * attempt)


def kick(name):
    api(name, "/dispatches", {"ref": "main"})
    print("Dispatched", name, flush=True)


def recent_runs(name, event=None):
    query = {"per_page": 12, "branch": "main"}
    if event:
        query["event"] = event
    return api(name, "/runs?" + urllib.parse.urlencode(query))["workflow_runs"]


def date_of(run):
    return dt.datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))


def check(now):
    slot = max(s for s in SLOTS if s <= now)
    workflows = [(FEED, 21), (EDITOR, 37)]
    if now < AD_END:
        workflows.insert(0, (AD, 16))
    for name, age in workflows:
        try:
            records = recent_runs(name)
            threshold = now - dt.timedelta(minutes=age)
            if name == AD:
                threshold = max(threshold, slot)
            active = any(r["status"] in {"queued", "in_progress", "waiting", "requested", "pending"} for r in records)
            fresh = any(date_of(r) >= threshold and r["conclusion"] in {"success", "failure", "timed_out"} for r in records)
            if not active and not fresh:
                kick(name)
        except (urllib.error.URLError, TimeoutError) as exc:
            print("Retry on next tick", name, type(exc).__name__, flush=True)


def main():
    until = time.monotonic() + 9 * 60
    now = dt.datetime.now(UTC)
    if FIRST <= now < END:
        try:
            regular = [(FEED, 38), (EDITOR, 78)]
            if now < AD_END:
                regular.insert(0, (AD, 38))
            for name, minutes in regular:
                events = recent_runs(name, event="schedule")
                good = [r for r in events if r["conclusion"] == "success" and date_of(r) >= now - dt.timedelta(minutes=minutes)]
                if len(good) < 2:
                    break
            else:
                print("The active regular schedules each delivered two recent successful runs; reserve released.", flush=True)
                return
        except (urllib.error.URLError, TimeoutError):
            pass
    while True:
        now = dt.datetime.now(UTC)
        if now < FIRST or now >= END:
            print("Campaign timer closed", flush=True)
            return
        check(now)
        if time.monotonic() >= until:
            kick(SELF)
            return
        upcoming = [s.timestamp() - time.time() for s in SLOTS + [AD_END, END] if s > now]
        time.sleep(max(2, min([140, max(2, until - time.monotonic())] + upcoming)))


if __name__ == "__main__":
    main()

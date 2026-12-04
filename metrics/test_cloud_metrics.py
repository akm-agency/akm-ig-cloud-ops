import contextlib
from datetime import datetime, timedelta, timezone
import gzip
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from checkpoints import checkpoints
from collect import archive, collect, recent_samples, run, seed_laptop
from meta_reader import Reader, Stop, accounts_from_env
from publication_metrics import Store


AT = datetime(2026, 12, 4, 21, tzinfo=timezone.utc)
ACCOUNT = dict(username="a", ig_id="1", token="test-only-secret")


def insight(**values):
    return {"data": [{"name": key, "values": [{"value": value}]} for key, value in values.items()]}


def media(media_id, product, code, hours=24):
    return dict(id=media_id, media_product_type=product, media_type="VIDEO",
                permalink="https://www.instagram.com/p/" + code + "/",
                timestamp=(AT - timedelta(hours=hours)).isoformat(), like_count=5,
                comments_count=0, insights=insight(reach=100, views=110, shares=1, saved=2))


class Stub:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def get(self, path, token, **params):
        self.calls.append((path, params))
        value = self.pages.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


class Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.report = {"started": AT.isoformat(), "accounts": {}, "errors": []}

    def test_collector_pages_secrets_optional_attribution_and_zero(self):
        a, b = media("11", "FEED", "aa"), media("12", "REELS", "bb")
        story = media("13", "STORY", "st")
        ad = dict(media("15", "FEED", "ad"), caption="promo code secret signature")
        api = Stub([{"data": [a, b], "paging": {"next": "https://rogue.invalid/?token=hidden", "cursors": {"after": "next-page"}}},
                    {"data": [a, story, ad, media("14", "FEED", "too_old", 220)]}, insight(follows=0), insight()])
        collect(api, [ACCOUNT], self.store, self.report, now=lambda: AT)
        self.assertEqual(self.report["accounts"]["a"], {"posts": 3, "reach": 3, "follows": 1})
        self.assertEqual([p for p, _ in api.calls], ["1/media", "1/media", "11/insights", "15/insights"])
        self.assertEqual(api.calls[1][1]["after"], "next-page")
        files = archive(self.state, self.store)
        self.assertEqual(archive(self.state, self.store), files)
        plain = "".join(gzip.decompress((self.state / path).read_bytes()).decode() for path in files)
        for secret in ("test-only-secret", "secret signature", "rogue.invalid"):
            self.assertNotIn(secret, plain)
        results = {r["code"]:r for r in checkpoints(recent_samples(self.state, AT), AT)}
        self.assertEqual(set(results), {"aa", "bb"})
        self.assertEqual(results["aa"]["follows"], 0)
        self.assertEqual(results["aa"]["benchmarks"]["saves"]["value"], 2)
        self.assertIsNone(results["bb"]["follows"])
        self.assertEqual(results["bb"]["product"], "REELS")

    def test_failure_preserves_partial_observations_and_fallback_time(self):
        row = media("11", "FEED", "x")
        row.pop("insights")
        api = Stub([{"error": 100}, {"data": [row]}, insight(reach=150, shares=3), Stop("meta_quota")])
        times = iter([AT, AT + timedelta(minutes=3)])
        with self.assertRaisesRegex(Stop, "meta_quota"):
            collect(api, [ACCOUNT], self.store, self.report, now=lambda: next(times))
        self.assertNotIn("insights.metric", api.calls[1][1]["fields"])
        self.assertEqual(self.report["accounts"]["a"]["reach"], 1)
        archive(self.state, self.store)
        now = AT + timedelta(minutes=10)
        [post] = checkpoints(recent_samples(self.state, now), now)
        self.assertEqual(post["benchmarks"]["likes"]["value"], 5)
        self.assertIsNone(post["follows"])
        self.assertEqual(post["age_hours"], 24.05)

    def test_checkpoint_baseline_same_format_unique_prior_no_future_or_missing(self):
        for days in range(6):
            published = AT - timedelta(days=days+3)
            meta = {"product": "FEED", "media_type": "CAROUSEL_ALBUM"}
            for hour in (24, 72):
                at = published + timedelta(hours=hour)
                for minute, reach in ((0, 200 if days == 0 else 100), (10, 8000)):
                    self.store.save("a", str(days), published, at + timedelta(minutes=minute), {"reach": reach},
                                    source="cloud_meta", metadata=meta)
                # Attribution 15 minutes later cannot be silently attached.
                self.store.save("a", str(days), published, at + timedelta(minutes=15), {"follows": 300},
                                source="cloud_meta_follows", metadata=meta)
            for product, ad in (("REELS", False), ("FEED", True)):
                self.store.save("a", product+str(days), published, published+timedelta(hours=24), {"reach": 30000},
                                source="cloud_meta", metadata=dict(meta, product=product, ad=ad))
        archive(self.state, self.store)
        results = [r for r in checkpoints(recent_samples(self.state, AT), AT) if r["code"] == "0"]
        self.assertEqual([r["hour"] for r in results], [24, 72])
        for row in results:
            self.assertEqual(row["benchmarks"]["reach"], {"value": 200, "median":100, "n":5, "ratio":2.0})
            self.assertIsNone(row["follows"])

    def test_seed_contains_only_desktop_hourly_counters(self):
        database = self.state / "desktop.sqlite"
        with contextlib.closing(Store(database)) as desktop:
            for source in ("laptop_meta", "server_export"):
                desktop.save("a", source, AT - timedelta(hours=24), AT, dict(reach=9, extra=7),
                             comments=[{"text": "personal comment"}], source=source,
                             metadata={"product": "FEED", "media_type": "IMAGE", "caption": "sensitive"})
        result = seed_laptop(database, self.state / "state")
        self.assertEqual(result["seeded"], 1)
        self.assertEqual(result, seed_laptop(database, self.state / "state"))
        path = self.state / "state" / result["files"][0]
        row = json.loads(gzip.decompress(path.read_bytes()))
        self.assertEqual(row["metrics"], {"reach": 9})
        self.assertEqual(row["code"], "laptop_meta")
        self.assertEqual(set(row["metadata"]), {"product", "media_type", "ad"})
        self.assertNotIn("comments", row)

    def test_bad_credentials_write_safe_error_state_without_requests(self):
        with patch.dict(os.environ, META_ACCOUNTS_JSON=json.dumps([dict(ACCOUNT, ig_id="test-only-secret")])), patch("collect.Reader") as reader:
            with contextlib.redirect_stdout(None):
                self.assertEqual(run(self.state), 1)
            reader.assert_not_called()
        text = (self.state / "latest.json").read_text()
        self.assertNotIn(ACCOUNT["token"], text)
        self.assertEqual(json.loads(text)["stopped"], "invalid_account_credentials")
        with patch.dict(os.environ, META_ACCOUNTS_JSON=json.dumps([ACCOUNT])):
            self.assertEqual(accounts_from_env(), [ACCOUNT])

    def test_usage_guard_prevents_pending_requests(self):
        reader = Reader.__new__(Reader)
        reader.set_usage({"x-business-use-case-usage": '{"1":[{"call_count":86}]}'})
        with self.assertRaisesRegex(Stop, "meta_quota"):
            reader.get("11/insights", ACCOUNT["token"], metric="follows")

    def test_http_transport_read_only_token_in_header_only_and_sanitized_errors(self):
        reader = Reader.__new__(Reader)
        reader.base, reader.usage, reader.calls = "https://graph.facebook.com/v21.0", 0, 0
        reader.opener = Mock()
        response = io.BytesIO(json.dumps({"error":{"code":100, "message":ACCOUNT["token"]}}).encode())
        response.headers = {}
        reader.opener.open.return_value = response
        self.assertEqual(reader.get("11/insights", ACCOUNT["token"], metric="follows"), {"error":100})
        request = reader.opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertNotIn(ACCOUNT["token"], request.full_url)
        self.assertEqual(request.get_header("Authorization"), "Bearer " + ACCOUNT["token"])
        with self.assertRaisesRegex(ValueError, "invalid_media_path"):
            reader.get("https://bad.invalid/redirect", ACCOUNT["token"])
        self.assertEqual(reader.opener.open.call_count, 1)


if __name__ == "__main__":
    unittest.main()

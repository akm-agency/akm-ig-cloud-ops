"""Durable real observations and age-matched baselines; standard library only.

Callers MUST pass the original source snapshot time as observed_at. Poll time
cannot stand in for snapshot time: rereading a cache must not invent history.
Naive ISO timestamps and datetimes mean Moscow (UTC+03:00). Returned timestamps
are explicit UTC ISO strings. Every distinct observation is retained, including
multiple observations within an hour; comparisons choose one nearest per metric
per post, allowing independently timestamped public/private counters.
"""
import hashlib
import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

MSK = timezone(timedelta(hours=3))


def _time(value):
    if isinstance(value, (float, int)):
        return float(value)
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if value.tzinfo is None:
        value = value.replace(tzinfo=MSK)
    return value.timestamp()


def _iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class Store:
    """One SQLite database; no network access. close() releases its connection."""

    def __init__(self, path):
        if str(path) != ':memory:':
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS publication_observations (
                id INTEGER PRIMARY KEY,
                account TEXT NOT NULL, code TEXT NOT NULL,
                published_at REAL NOT NULL, observed_at REAL NOT NULL,
                source TEXT NOT NULL, metrics TEXT NOT NULL, metadata TEXT NOT NULL,
                UNIQUE(account, code, source, observed_at)
            );
            CREATE INDEX IF NOT EXISTS publication_age_lookup
                ON publication_observations(account, published_at, observed_at);
            CREATE TABLE IF NOT EXISTS publication_comments (
                account TEXT NOT NULL, code TEXT NOT NULL, comment_key TEXT NOT NULL,
                body TEXT NOT NULL, first_seen REAL NOT NULL,
                PRIMARY KEY(account, code, comment_key)
            );
        ''')

    def close(self):
        self.db.close()

    def save(self, account, code, published_at, observed_at, metrics,
             comments=None, source='', metadata=None):
        """Return True only for a new observation; exact retries never rewrite it.

        metrics is a mapping of counters (zero retained; unavailable excluded).
        comments is a list of complete JSON dictionaries, never a top-N trim.
        Stable cid/id deduplicates comments; otherwise author/time/text hash does.
        Comments are merged even on retries, preserving all earlier comments.
        metadata is an arbitrary JSON dictionary saved with this observation.
        """
        published, observed = _time(published_at), _time(observed_at)
        if observed < published:
            raise ValueError('observation precedes publication')
        valid = {k: v for k, v in metrics.items() if _number(v)}
        with self.db:
            cursor = self.db.execute('''INSERT OR IGNORE INTO publication_observations
                (account, code, published_at, observed_at, source, metrics, metadata)
                VALUES (?, ?, ?, ?, ?, ?, ?)''',
                (account, code, published, observed, source,
                 json.dumps(valid, ensure_ascii=False), json.dumps(metadata or {}, ensure_ascii=False)))
            inserted = cursor.rowcount == 1
            for comment in comments or []:
                stable = comment.get('cid') or comment.get('id')
                if stable is not None:
                    key = 'id:' + str(stable)
                else:
                    identity = [comment.get('username') or comment.get('author') or comment.get('user'),
                                comment.get('created_at') or comment.get('timestamp') or comment.get('at'),
                                comment.get('text')]
                    key = 'hash:' + hashlib.sha256(json.dumps(
                        identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                self.db.execute('''INSERT INTO publication_comments
                    (account, code, comment_key, body, first_seen) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(account, code, comment_key) DO UPDATE SET body=excluded.body''',
                    (account, code, key, json.dumps(comment, ensure_ascii=False), observed))
        return inserted

    def comments(self, account, code):
        """All complete comments, in first-seen order (stable insertion ties)."""
        return [json.loads(row['body']) for row in self.db.execute('''
            SELECT body FROM publication_comments WHERE account=? AND code=?
            ORDER BY first_seen, rowid''', (account, code))]

    @staticmethod
    def _snapshot(row):
        if row is None:
            return None
        return {'account': row['account'], 'code': row['code'],
                'published_at': _iso(row['published_at']),
                'observed_at': _iso(row['observed_at']),
                'age_hours': (row['observed_at'] - row['published_at']) / 3600,
                'source': row['source'], 'metrics': json.loads(row['metrics']),
                'metadata': json.loads(row['metadata'])}

    def latest(self, account, code=None):
        """Latest snapshot dict for code (or None); without code, list per post."""
        if code is not None:
            return self._snapshot(self.db.execute('''SELECT * FROM publication_observations
                WHERE account=? AND code=? ORDER BY observed_at DESC, id DESC LIMIT 1''',
                (account, code)).fetchone())
        rows = self.db.execute('''SELECT * FROM publication_observations WHERE account=?
            ORDER BY observed_at DESC, id DESC''', (account,))
        latest = {}
        for row in rows:
            if row['code'] not in latest:
                latest[row['code']] = self._snapshot(row)
        return list(latest.values())

    def compare(self, account, code, age_hours, now=None, lookback_days=30,
                tolerance_minutes=30, current_metrics=None):
        """Compare prior posts at requested age, without interpolation.

        now is the current source observation time (UTC wallclock if omitted).
        Only posts published in [target publication-lookback, target publication)
        and observations available by now qualify. Each post contributes its
        nearest observed value per metric within tolerance; ties choose earlier
        observation. Missing fields in a snapshot cannot mask a nearby sample.
        Hour-bucket timestamps remain stored but cannot establish exact elapsed
        age and are excluded from baseline samples and target numerators.
        current_metrics, if supplied, MUST describe the requested age. Otherwise
        each numerator comes from its nearest target observation within tolerance.
        Missing counters never become zero. No target observation means no ratio.
        """
        if age_hours < 0 or tolerance_minutes < 0 or lookback_days < 0:
            raise ValueError('age, tolerance and lookback must be nonnegative')
        cutoff = _time(now) if now is not None else datetime.now(timezone.utc).timestamp()
        target = self.db.execute('''SELECT * FROM publication_observations
            WHERE account=? AND code=? AND observed_at<=?
            ORDER BY observed_at DESC, id DESC LIMIT 1''', (account, code, cutoff)).fetchone()
        result = {'age_hours': age_hours, 'tolerance_minutes': tolerance_minutes,
                  'lookback_days': lookback_days, 'metrics': {},
                  'note': 'Real observations only; one nearest value per metric per prior post at the same age. Hour-bucket timestamps excluded.'}
        if target is None:
            result['note'] = 'No target publication observed by the comparison time.'
            return result
        desired, tolerance = age_hours * 3600, tolerance_minutes * 60
        rows = self.db.execute('''SELECT * FROM publication_observations
            WHERE account=? AND observed_at<=? AND
            ((code!=? AND published_at>=? AND published_at<?) OR code=?)
            ORDER BY observed_at, id''',
            (account, cutoff, code, target['published_at'] - lookback_days * 86400,
             target['published_at'], code))
        nearest = {}
        for row in rows:
            if json.loads(row['metadata']).get('timestamp_precision') == 'hour_bucket':
                continue
            distance = abs(row['observed_at'] - row['published_at'] - desired)
            if distance > tolerance:
                continue
            for metric, value in json.loads(row['metrics']).items():
                key = (row['code'], metric)
                if key not in nearest or distance < nearest[key][0]:
                    nearest[key] = (distance, value)
        current = current_metrics
        if current is None:
            current = {metric: value for (post_code, metric), (_, value) in nearest.items()
                       if post_code == code}
        values = {}
        for (other_code, metric), (_, value) in nearest.items():
            if other_code != code:
                values.setdefault(metric, []).append(value)
        for metric in sorted(set(values) | set(current)):
            samples = values.get(metric, [])
            mean = sum(samples) / len(samples) if samples else None
            numerator = current.get(metric)
            ratio = numerator / mean if mean and _number(numerator) else None
            result['metrics'][metric] = {'mean': mean, 'n': len(samples), 'ratio': ratio}
        return result

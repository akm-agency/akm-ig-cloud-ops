"""Read-only HTTPS transport for Meta. Credentials never enter URLs or diagnostics."""
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request


class Stop(Exception):
    """Stop collecting and keep previously observed counters."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def error_code(raw, fallback):
    if isinstance(raw, dict):
        code = raw.get("code")
        if type(code) is int or (isinstance(code, str) and re.fullmatch(r"[0-9]{1,10}", code)):
            return int(code)
    return fallback


def accounts_from_env():
    try:
        rows = json.loads(os.environ.get("META_ACCOUNTS_JSON", ""))
    except (ValueError, TypeError):
        raise ValueError("invalid_META_ACCOUNTS_JSON") from None
    if not isinstance(rows, list) or not rows:
        raise ValueError("empty_or_invalid_META_ACCOUNTS_JSON")
    accounts = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid_account_record")
        username = str(row.get("username") or "").lower().lstrip("@")
        ig_id = str(row.get("ig_id") or "")
        token = row.get("token")
        if (not re.fullmatch(r"[a-z0-9._]{1,30}", username)
                or not re.fullmatch(r"[0-9]+", ig_id)
                or not isinstance(token, str) or not token or re.search(r"\s", token)):
            raise ValueError("invalid_account_credentials")
        if username in seen:
            raise ValueError("duplicate_account_username")
        accounts.append({"username": username, "ig_id": ig_id, "token": token})
        seen.add(username)
    return accounts


def verified_country(opener):
    """Same route rule as the desktop collector, using the runner's direct egress."""
    for url in ("https://api.country.is/", "https://ipinfo.io/json"):
        try:
            with opener.open(urllib.request.Request(url, headers={"User-Agent": "akm-metrics/1"}), timeout=10) as response:
                country = str(json.load(response).get("country") or "").upper()
        except (OSError, ValueError, AttributeError, http.client.HTTPException):
            continue
        if country == "RU":
            break
        if re.fullmatch("[A-Z]{2}", country):
            return country
    raise Stop("no_verified_network_route")


class Reader:
    def __init__(self):
        version = os.environ.get("META_GRAPH_VERSION", "v21.0")
        if not re.fullmatch(r"v[0-9]+\.[0-9]+", version):
            raise ValueError("invalid_META_GRAPH_VERSION")
        self.base = "https://graph.facebook.com/" + version
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        self.country = verified_country(self.opener)
        self.usage = 0
        self.calls = 0

    def set_usage(self, headers):
        """Respect both app and business use case quotas, as in graph_api.Api."""
        values = []
        for name in ("x-app-usage", "x-business-use-case-usage"):
            try:
                usage = json.loads(headers.get(name) or "{}")
                entries = [usage] if name == "x-app-usage" else [row for group in usage.values() for row in group]
                values.extend(float(row.get(k, 0)) for row in entries for k in ("call_count", "total_cputime", "total_time"))
            except (ValueError, TypeError, AttributeError):
                continue
        if values:
            self.usage = max(values)

    def get(self, path, token, **params):
        if self.usage >= 85:
            raise Stop("meta_quota")
        if not re.fullmatch(r"[0-9]+/(?:media|insights)", path):
            raise ValueError("invalid_media_path")
        url = self.base + "/" + path + "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
        for attempt in range(3):
            self.calls += 1
            try:
                with self.opener.open(request, timeout=30) as response:
                    self.set_usage(response.headers)
                    data = json.load(response)
                    if not isinstance(data, dict):
                        raise ValueError("unexpected_response")
                    if "error" in data:
                        code = error_code(data["error"], "api_error")
                        if code in (4, 17, 32, 613, 429):
                            raise Stop("meta_quota")
                        return {"error": code}
                    return data
            except urllib.error.HTTPError as exc:
                self.set_usage(exc.headers)
                with exc:
                    try:
                        code = error_code(json.load(exc)["error"], exc.code)
                    except (KeyError, TypeError, ValueError):
                        code = exc.code
                if code in (4, 17, 32, 613, 429) or exc.code == 429 or self.usage >= 85:
                    raise Stop("meta_quota") from None
                if attempt == 2 or (exc.code < 500 and code not in (1, 2)):
                    return {"error": code}
            except (OSError, http.client.HTTPException, ValueError):
                if attempt == 2:
                    raise Stop("network_unavailable") from None
            time.sleep(2 ** attempt)

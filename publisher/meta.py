"""Facebook-login Instagram publishing. Mutating HTTP requests are never replayed by the client."""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from transport import git


class Failure(RuntimeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(url, token, params=None):
    data = None if params is None else urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(url, data=data, headers={
        "Authorization": "Bearer " + token, "Accept": "application/json",
        "User-Agent": "akm-cloud-publisher",
    })
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=45) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            detail = json.load(exc).get("error", {})
            code = str(detail.get("code", "")) + "/" + str(detail.get("error_subcode", ""))
        except (ValueError, AttributeError):
            code = ""
        raise Failure(f"HTTP {exc.code} {code}") from None
    except (OSError, ValueError):
        raise Failure("Network or response error") from None


def signed_slides(root, job):
    repo = os.environ.get("GITHUB_REPOSITORY", "akm-agency/akm-ig-cloud-ops")
    if repo != "akm-agency/akm-ig-cloud-ops":
        raise Failure("Unexpected private asset repository")
    head = git(root, "rev-parse", "HEAD").decode().strip()
    token = os.environ["GITHUB_TOKEN"]
    urls = []
    for slide in job.slides:
        path = slide.relative_to(root).as_posix()
        doc = request(f"https://api.github.com/repos/{repo}/contents/{path}?ref={head}", token)
        url = doc.get("download_url", "")
        loc = urllib.parse.urlsplit(url)
        oid = git(root, "hash-object", "--", str(slide)).decode().strip()
        if (loc.scheme != "https" or loc.netloc != "raw.githubusercontent.com" or
                not loc.path.startswith(f"/{repo}/") or not loc.query or doc.get("sha") != oid):
            raise Failure("Missing authenticated temporary URL for the reviewed JPEG")
        urls.append(url)
    return urls


class Meta:
    def __init__(self, account):
        self.token = account["token"]
        self.user = str(account["ig_id"])
        self.name = account["username"].lower()
        version = os.environ.get("META_GRAPH_VERSION", "v21.0")
        if not re.fullmatch(r"v[0-9]{1,2}\.0", version) or not self.user.isdigit():
            raise ValueError("Invalid Meta version or account")
        self.base = f"https://graph.facebook.com/{version}/"

    def get(self, path, **params):
        return request(self.base + path + "?" + urllib.parse.urlencode(params), self.token)

    def verify_account(self):
        if self.get(self.user, fields="id,username").get("username", "").lower() != self.name:
            raise Failure("Meta token/account identity mismatch")

    def status(self, cid):
        return self.get(cid, fields="status_code")["status_code"]

    def wait(self, cid):
        for _ in range(24):
            code = self.status(cid)
            if code == "FINISHED":
                return
            if code in ("EXPIRED", "ERROR", "PUBLISHED"):
                raise Failure("Unexpected new container state " + code)
            time.sleep(5)
        raise Failure("Meta is still processing new container")

    def recent(self):
        return self.get(self.user + "/media", limit=100,
                        fields="id,caption,permalink,timestamp,media_type,media_product_type")["data"]

    def create(self, **params):
        return request(self.base + self.user + "/media", self.token, params)["id"]

    def prepare(self, urls, caption):
        if len(urls) == 1:
            cid = self.create(image_url=urls[0], caption=caption)
        else:
            children = [self.create(image_url=url, is_carousel_item="true") for url in urls]
            for child in children:
                self.wait(child)
            cid = self.create(media_type="CAROUSEL", children=",".join(children), caption=caption)
        self.wait(cid)
        return cid

    def publish(self, cid):
        return request(self.base + self.user + "/media_publish", self.token, {"creation_id": cid})["id"]

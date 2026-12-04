"""Offline browser test of the existing pult click → cloud-versioned editor decision."""
import base64
import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright
from pult import patch_ui


def main(template):
    key = "acct__cloud-20261205-test"
    card = {"key":key,"account":"acct","cloud":True,"manual":False,"slides":["photo.enc"],
            "headline":"Test review","status":"ready","caption":"Test caption","version":"frozen-version",
            "critic":{"score":8}}
    baseline = {"updated":"06:21","accounts":[{"name":"acct","windows":["01-02","20-21"],
                "per_day":2,"max_per_day":2}],"posts":[],"building":[],"hist":{},"slots":[],"plan":[]}
    bootstrap = ("<script>window.akmKey=Promise.resolve();window.akmData=async()=>(" +
                 json.dumps(baseline) + ");window.akmOpen=async x=>x;window.akmSeal=async x=>x;</script>")
    html = patch_ui(template.read_text(encoding="utf-8")).replace(
        "<script>\nwindow.akmKey",bootstrap+"<script>\nwindow.akmKey")
    writes = []
    def route(r):
        url = r.request.url
        if url == "http://pult.test/":
            r.fulfill(body=html,content_type="text/html")
        elif r.request.method == "PUT":
            body = json.loads(r.request.post_data)
            writes.append((body["branch"],json.loads(base64.b64decode(body["content"]))))
            r.fulfill(json={})
        elif url.endswith("/user"):
            r.fulfill(json={"login":"fixture-editor"})
        elif "pulse-cloud/cards.enc" in url:
            r.fulfill(body=json.dumps({"posts":[card]}),content_type="application/octet-stream")
        else:
            r.fulfill(status=404,body="{}")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True,channel="msedge")
        page = browser.new_page(viewport={"width":1400,"height":950})
        page.route("**/*",route)
        page.add_init_script("localStorage.setItem('akm-gh','fixture');localStorage.setItem('akm-stg','wait')")
        errors = []
        page.on("pageerror",lambda e: errors.append(str(e)))
        page.goto("http://pult.test/")
        page.wait_for_load_state("networkidle")
        assert page.get_by_text("Облако · API",exact=True).count()
        page.locator(f'[data-open="{key}"]').first.click()
        page.locator('[data-act="approved"]').click()
        page.wait_for_timeout(300)
        assert not errors,errors
        branch,mapping = writes.pop()
        accepted = mapping[key]
        assert (branch,accepted["decision"],accepted["cloud_version"],accepted["by"]) == (
            "pulse-inbox","approved","frozen-version","fixture-editor")
        assert accepted["slot"] and accepted["cloud_edit_at"] is None
        print("Actual pult click: authenticated editor, chosen slot, version bound, existing queue branch.")
        browser.close()


if __name__=="__main__":
    main(Path(sys.argv[1]))

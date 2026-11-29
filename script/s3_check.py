"""Real-browser verification of what the page shows of the S3 frontend, with an
S3 client that is not the browser.

It needs a drive manager that serves S3, with sign-in off:

    ALOELITE_S3=1 ALOELITE_S3_ACCESS_KEY=AKIACHECK ALOELITE_S3_SECRET_KEY=check-secret \\
        ALOELITE_ROOT=/tmp/checkroot ALOELITE_API_PORT=8437 aloelite-web &
    python script/s3_check.py           # CHROMIUM=/path/to/chrome to override

It makes a drive of its own with a plain volume and an encrypted one, named
for the run, so the data root need not be empty. The page sets nothing about
S3, so it only reads: a volume's Info card says what a client is told (the
bucket, the endpoint, how it is addressed) and that the volume is served.
An S3 client (botocore, as manager/test_s3.py uses) then writes an object
and asks for one that is not there, and the card says so: the last write,
one write with its size, one error with its code. The encrypted volume,
which this browser has not attached, is not served and the card says why.
On a phone it checks that the section fits the card.

A host that does not serve S3 has no such section: script/webdav_check.py
checks that, in CI. A volume mounted on the host is not covered here,
because a browser check has no FUSE: manager/test_s3.py covers it.
Exit status is 0 only if every check passes.
"""

import os
import sys

from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.session import get_session
from playwright.sync_api import sync_playwright

BASE = os.environ.get("ALOELITE_BASE", "http://127.0.0.1:8437")
KEY = os.environ.get("ALOELITE_S3_ACCESS_KEY", "AKIACHECK")
SECRET = os.environ.get("ALOELITE_S3_SECRET_KEY", "check-secret")
CHROMIUM = os.environ.get("CHROMIUM")
SHOTS = os.environ.get("ALOELITE_SHOTS")  # a directory: also save screenshots
H = {"X-Aloelite": "1"}
# A bucket is a volume's name, and an S3 client takes no space in one.
PLAIN, ENCRYPTED = f"replica-{os.getpid()}", f"sealed-{os.getpid()}"
PIN = "s3cret"
BODY = b"w" * 3000
failures = []
page_errors = []


def check(name, cond):
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        failures.append(name)


def shot(page, name):
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, name))


def open_info(page, name):
    """A volume's Info card, once its S3 section has the server's answer."""
    page.get_by_role("button", name=f"More actions for {name}").click()
    page.get_by_role("link", name="Info", exact=True).locator("visible=true").click()
    card = page.locator("#infoModal")
    card.locator("#infoS3Status").wait_for(state="visible")
    # the card has stopped moving, so a screenshot and a click land on it
    page.wait_for_function(
        "() => document.querySelector('#infoModal').classList.contains('show')"
        " && getComputedStyle(document.querySelector('#infoModal .modal-dialog')).transform === 'none'"
    )
    return card


def close_info(page):
    page.locator("#infoModal .btn-close").click()
    page.locator("#infoModal").wait_for(state="hidden")


def rows(card):
    """The S3 section as {label: value}."""
    labels = card.locator("#infoS3Props dt").all_inner_texts()
    values = card.locator("#infoS3Props dd").all_inner_texts()
    return dict(zip(labels, (v.strip() for v in values)))


def watch(page):
    page.on("pageerror", lambda e: page_errors.append(str(e)))
    page.on("console", lambda m: page_errors.append(m.text) if m.type == "error" else None)


s3 = get_session().create_client(
    "s3",
    endpoint_url=BASE,
    aws_access_key_id=KEY,
    aws_secret_access_key=SECRET,
    region_name="us-east-1",
    config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 1}),
)

with sync_playwright() as pw:
    browser = pw.chromium.launch(**({"executable_path": CHROMIUM} if CHROMIUM else {}))
    ctx = browser.new_context(viewport={"width": 1280, "height": 900}, device_scale_factor=2)
    # A headless browser refuses the clipboard unless it is granted, where a
    # person's browser allows a click to write to it.
    ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=BASE)
    page = ctx.new_page()
    watch(page)
    api = page.request
    v1 = api.post(f"{BASE}/volumes", data={"name": PLAIN}, headers=H).json()["id"]
    fid = [f for f in api.get(f"{BASE}/filesystems").json() if any(v["id"] == v1 for v in f["volumes"])][0]["id"]
    api.post(f"{BASE}/volumes", data={"name": ENCRYPTED, "fs_id": fid, "encrypted": True, "pin": PIN}, headers=H)
    check("the host serves S3 (ALOELITE_S3=1)", api.get(f"{BASE}/s3").json().get("enabled") is True)

    page.goto(BASE + "/")
    card = open_info(page, PLAIN)
    check("the Info card has an S3 section", card.locator("#infoS3 h6").inner_text().upper() == "S3")
    row = rows(card)
    check("it names the bucket, which is the volume's name: %r" % row.get("Bucket"), row.get("Bucket") == PLAIN)
    check(
        "the endpoint is the page's origin, addressed path-style: %r" % row.get("Endpoint"),
        card.locator("#infoS3Url").inner_text() == BASE and row.get("Addressing") == "Path-style",
    )
    check(
        "served, and nothing done yet: %r" % row,
        row.get("Status") == "Served"
        and (row.get("Last write"), row.get("Writes"), row.get("Reads"), row.get("Errors")) == ("None", "0", "0", "0")
        and row.get("Counted since"),
    )
    check(
        "nothing in the section sets anything: one button, Copy",
        card.locator("#infoS3 button").all_inner_texts() == ["Copy"]
        and card.locator("#infoS3 select, #infoS3 input").count() == 0,
    )
    card.locator("#infoS3Copy").click()
    page.get_by_text("Endpoint copied").wait_for(state="visible")
    check("Copy puts the endpoint on the clipboard and says so", page.evaluate("navigator.clipboard.readText()") == BASE)
    close_info(page)

    # what a replica does: a write, and here a read of a key that is not there
    s3.put_object(Bucket=PLAIN, Key="db/generations/0001/wal/0000.wal", Body=BODY)
    try:
        s3.get_object(Bucket=PLAIN, Key="db/absent")
    except ClientError:
        pass
    card = open_info(page, PLAIN)
    row = rows(card)
    check(
        "after a write the card says when, how many and how much: %r" % row,
        row.get("Last write") not in ("None", "", None) and row.get("Writes") == "1 · 2.9 KB",
    )
    check(
        "a refused request is counted with its code: %r" % row.get("Errors"),
        (row.get("Errors") or "").startswith("1 · last NoSuchKey, "),
    )
    shot(page, "s3-info-card.png")
    close_info(page)

    # an encrypted volume this browser has not attached: the frontend has no PIN
    card = open_info(page, ENCRYPTED)
    row = rows(card)
    check("an encrypted volume nobody attached is not served, and the card says why: %r" % row.get("Status"), row.get("Status") == "Not served: Encrypted, not attached")
    try:
        s3.list_objects(Bucket=ENCRYPTED)
        refused = ""
    except ClientError as e:
        refused = e.response["Error"]["Code"]
    check("and an S3 client is refused it (%s)" % refused, refused == "AccessDenied")
    shot(page, "s3-info-card-locked.png")
    close_info(page)
    ctx.close()

    # a phone
    ctx = browser.new_context(
        viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True
    )
    page = ctx.new_page()
    watch(page)
    page.goto(BASE + "/")
    card = open_info(page, PLAIN)
    last = card.locator("#infoS3Since")
    last.scroll_into_view_if_needed()
    boxes = [card.locator(sel).bounding_box() for sel in ("#infoS3Url", "#infoS3Errors", "#infoS3Since")]
    check(
        "phone: the section fits the card (%r)" % boxes,
        all(b and b["x"] >= 0 and b["x"] + b["width"] <= 390 for b in boxes),
    )
    check("phone: no sideways scroll", page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
    shot(page, "s3-phone-card.png")
    ctx.close()
    browser.close()

check("no page errors: %r" % page_errors[:5], not page_errors)
print("\n" + ("ALL PASS" if not failures else f"{len(failures)} FAILED: {failures}"))
sys.exit(1 if failures else 0)

"""Real-browser verification of the page's WebDAV settings, with a WebDAV
client that is not the browser.

It needs a drive manager that serves WebDAV, with sign-in off:

    ALOELITE_WEBDAV=1 ALOELITE_ROOT=/tmp/checkroot ALOELITE_API_PORT=8437 \\
        aloelite-web &
    python script/webdav_check.py       # CHROMIUM=/path/to/chrome to override

It makes a drive of its own with three volumes, so the data root need not be
empty: CI runs it after browser_check.py, against the same manager. It runs
once per data root, because a second run would find two drives of its name.
It turns
WebDAV off and on from a volume's Info card and from the drive's menu, and
after each change asks for the volume the way a WebDAV client does (a
PROPFIND with no cookie): 207 when it is served, 404 when it is not, 401 for
an encrypted volume without its PIN. On a phone it does the same and checks
that the address fits the card.

A volume mounted on the host (409) is not covered here, because a browser
check has no FUSE: manager/test_webdav_settings.py covers it.
Exit status is 0 only if every check passes.
"""

import http.client
import os
import sys
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

BASE = os.environ.get("ALOELITE_BASE", "http://127.0.0.1:8437")
CHROMIUM = os.environ.get("CHROMIUM")
SHOTS = os.environ.get("ALOELITE_SHOTS")  # a directory: also save screenshots
H = {"X-Aloelite": "1"}
DRIVE = "Family photos"
PLAIN, SIBLING, ENCRYPTED = "2024", "raw files", "safe"
PIN = "s3cret"
SERVED, NOT_SERVED, PIN_WANTED = 207, 404, 401
failures = []
page_errors = []


def check(name, cond):
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        failures.append(name)


def shot(page, name):
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, name))


def propfind(url):
    """The status a WebDAV client that is not this browser gets."""
    u = urlsplit(url)
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=10)
    c.request("PROPFIND", u.path, headers={"Depth": "0"})
    status = c.getresponse().status
    c.close()
    return status


def open_info(page, name):
    page.get_by_role("button", name=f"More actions for {name}").click()
    page.get_by_role("link", name="Info", exact=True).locator("visible=true").click()
    card = page.locator("#infoModal")
    card.locator("#infoProps").wait_for(state="visible")
    # the card has stopped moving, so a screenshot and a click land on it
    page.wait_for_function(
        "() => document.querySelector('#infoModal').classList.contains('show')"
        " && getComputedStyle(document.querySelector('#infoModal .modal-dialog')).transform === 'none'"
    )
    return card


def close_info(page):
    page.locator("#infoModal .btn-close").click()
    page.locator("#infoModal").wait_for(state="hidden")


def drive_menu(page):
    page.get_by_role("button", name=f"Actions for {DRIVE}").click()


def drive_webdav(page, click, then):
    """Click one of the drive's two WebDAV actions and wait until its menu
    offers the other, which is when the page has the server's answer."""
    drive_menu(page)
    page.get_by_role("link", name=click).click()
    page.wait_for_function(
        "(label) => [...document.querySelectorAll('.rail-fs .dropdown-item')]"
        ".some(a => a.textContent === label && a.parentElement.style.display !== 'none')",
        arg=then,
    )


def watch(page):
    page.on("pageerror", lambda e: page_errors.append(str(e)))
    page.on("console", lambda m: page_errors.append(m.text) if m.type == "error" else None)


with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=CHROMIUM)
    ctx = browser.new_context(viewport={"width": 1280, "height": 900}, device_scale_factor=2)
    # A headless browser refuses the clipboard unless it is granted, where a
    # person's browser allows a click to write to it.
    ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=BASE)
    page = ctx.new_page()
    watch(page)
    api = page.request
    v1 = api.post(f"{BASE}/volumes", data={"name": PLAIN}, headers=H).json()["id"]
    fid = [f for f in api.get(f"{BASE}/filesystems").json() if any(v["id"] == v1 for v in f["volumes"])][0]["id"]
    api.patch(f"{BASE}/filesystems/{fid}", data={"display_name": DRIVE}, headers=H)
    v2 = api.post(f"{BASE}/volumes", data={"name": SIBLING, "fs_id": fid}, headers=H).json()["id"]
    v3 = api.post(
        f"{BASE}/volumes", data={"name": ENCRYPTED, "fs_id": fid, "encrypted": True, "pin": PIN}, headers=H
    ).json()["id"]
    sibling_url = f"{BASE}/dav/{v2}/"

    page.goto(BASE + "/")
    drive_menu(page)
    check(
        "served by default: the drive's menu offers Turn off WebDAV, not Turn on",
        page.get_by_role("link", name="Turn off WebDAV").is_visible()
        and not page.get_by_role("link", name="Turn on WebDAV").is_visible(),
    )
    shot(page, "webdav-drive-menu.png")
    page.keyboard.press("Escape")

    # a volume's Info card
    card = open_info(page, PLAIN)
    dav = card.locator("#infoDav")
    check("the Info card has a WebDAV section", dav.is_visible() and dav.locator("h6").inner_text().upper() == "WEBDAV")
    sel = card.locator("#infoDavSel")
    check(
        "unset, it says what the drive gives: %r" % sel.locator("option:checked").inner_text(),
        sel.input_value() == "drive" and sel.locator("option:checked").inner_text() == "Same as the drive (On)",
    )
    url = card.locator("#infoDavUrl").inner_text()
    check("the address is the page's origin and the volume's path: %s" % url, url == f"{BASE}/dav/{v1}/")
    check("a WebDAV client gets the volume at that address (207)", propfind(url) == SERVED)
    check("a plain volume names no password", not dav.get_by_text("Password").is_visible())
    shot(page, "webdav-info-card.png")

    sel.select_option("off")
    card.locator("#infoDavUrl").wait_for(state="hidden")
    check(
        "Off: no address on the card, and the control stays on Off",
        sel.input_value() == "off" and not dav.get_by_text("Address").is_visible(),
    )
    check("Off: the client is told there is no such volume (404)", propfind(url) == NOT_SERVED)
    check("the other volume of the drive is still served (207)", propfind(sibling_url) == SERVED)
    close_info(page)

    # the drive's switch
    drive_webdav(page, "Turn off WebDAV", "Turn on WebDAV")
    drive_menu(page)
    check(
        "the drive turned off: its menu now offers Turn on WebDAV",
        page.get_by_role("link", name="Turn on WebDAV").is_visible()
        and not page.get_by_role("link", name="Turn off WebDAV").is_visible(),
    )
    page.keyboard.press("Escape")
    check("the drive turned off: its other volume is gone for the client (404)", propfind(sibling_url) == NOT_SERVED)
    card = open_info(page, SIBLING)
    check(
        "a volume of that drive says: %r" % card.locator("#infoDavSel option:checked").inner_text(),
        card.locator("#infoDavSel option:checked").inner_text() == "Same as the drive (Off)"
        and not card.locator("#infoDavUrl").is_visible(),
    )
    close_info(page)

    # a volume's own setting wins
    card = open_info(page, PLAIN)
    card.locator("#infoDavSel").select_option("on")
    card.locator("#infoDavUrl").wait_for(state="visible")
    check(
        "On in a drive that is off: served (207), its sibling not (404)",
        propfind(url) == SERVED and propfind(sibling_url) == NOT_SERVED,
    )
    card.locator("#infoDavCopy").click()
    page.get_by_text("Address copied").wait_for(state="visible")
    check("Copy puts the address on the clipboard and says so", page.evaluate("navigator.clipboard.readText()") == url)
    card.locator("#infoDavSel").select_option("drive")
    card.locator("#infoDavUrl").wait_for(state="hidden")
    check("back to the drive's setting: not served (404)", propfind(url) == NOT_SERVED)
    close_info(page)
    drive_webdav(page, "Turn on WebDAV", "Turn off WebDAV")
    check("the drive turned on again: both served (207)", propfind(url) == SERVED and propfind(sibling_url) == SERVED)

    # an encrypted volume this browser has not attached
    card = open_info(page, ENCRYPTED)
    dav = card.locator("#infoDav")
    check(
        "encrypted, not attached here: a property, not a control: %r" % card.locator("#infoDavStatus").inner_text(),
        card.locator("#infoDavStatus").is_visible()
        and card.locator("#infoDavStatus").inner_text() == "On"
        and not card.locator("#infoDavSel").is_visible(),
    )
    check(
        "its password is named",
        "The volume's PIN" in dav.inner_text() and card.locator("#infoDavUrl").inner_text() == f"{BASE}/dav/{v3}/",
    )
    check("without the PIN the client is asked for it (401)", propfind(f"{BASE}/dav/{v3}/") == PIN_WANTED)
    shot(page, "webdav-info-card-encrypted.png")
    close_info(page)

    # the history
    page.goto(BASE + "/#/events")
    page.locator("#evKind").select_option(label="Drive WebDAV changed")
    page.get_by_text(f"set WebDAV off for drive {DRIVE}").first.wait_for(state="visible")
    page.locator("#evKind").select_option(label="Volume WebDAV changed")
    page.get_by_text(f"set WebDAV on for volume {PLAIN}").first.wait_for(state="visible")
    check(
        "the Events page says what was set, under its two kinds",
        page.get_by_text(f"set WebDAV to its drive's setting for volume {PLAIN}").first.is_visible(),
    )
    shot(page, "webdav-events.png")
    ctx.close()

    # a phone
    ctx = browser.new_context(
        viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True
    )
    page = ctx.new_page()
    watch(page)
    page.goto(BASE + "/")
    drive_menu(page)
    check("phone: the drive's menu offers Turn off WebDAV", page.get_by_role("link", name="Turn off WebDAV").is_visible())
    shot(page, "webdav-phone-menu.png")
    page.keyboard.press("Escape")
    card = open_info(page, PLAIN)
    u = card.locator("#infoDavUrl")
    u.scroll_into_view_if_needed()
    box = u.bounding_box()
    check("phone: the address fits the card (%r)" % box, box and box["x"] >= 0 and box["x"] + box["width"] <= 390)
    check("phone: no sideways scroll", page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
    shot(page, "webdav-phone-card.png")
    card.locator("#infoDavSel").select_option("off")
    u.wait_for(state="hidden")
    check("phone: Off from the card (404)", propfind(url) == NOT_SERVED)
    card.locator("#infoDavSel").select_option("drive")
    u.wait_for(state="visible")
    check("phone: back on (207)", propfind(url) == SERVED)
    ctx.close()
    browser.close()

check("no page errors: %r" % page_errors, not page_errors)
print("FAILED:" if failures else "ALL PASS", failures)
sys.exit(1 if failures else 0)

"""Real-browser verification of sign-in and the Users page.

`ui_check.py` and `browser_check.py` run against a drive manager with sign-in
off, which is the default. This one needs it on:

    ALOELITE_ADMIN_USER=root ALOELITE_ADMIN_PASSWORD='correct horse battery' \\
        ALOELITE_WEBDAV=1 ALOELITE_ROOT=/tmp/checkroot ALOELITE_API_PORT=8437 \\
        aloelite-web &
    python script/users_check.py        # CHROMIUM=/path/to/chrome to override

It walks what a person does: is refused, signs in, adds a user, signs out,
signs in as that user, and finds the session still there after a reload. As
that user it turns WebDAV on for a plain volume: the Info card names the
sign-in, and a WebDAV client that is not the browser is asked for one and is
served with the user's name and password. On a phone it checks that the
sign-in pane and the user menu fit the screen.
Exit status is 0 only if every check passes.
"""

import base64
import http.client
import os
import sys
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

BASE = os.environ.get("ALOELITE_BASE", "http://127.0.0.1:8437")
ADMIN = os.environ.get("ALOELITE_ADMIN_USER", "root")
ADMIN_PW = os.environ.get("ALOELITE_ADMIN_PASSWORD", "correct horse battery")
CHROMIUM = os.environ.get("CHROMIUM")
SHOTS = os.environ.get("ALOELITE_SHOTS")  # a directory: also save screenshots
H = {"X-Aloelite": "1"}
# A plain volume in a drive of its own, named for this run so that a rerun
# against the same data root finds one volume of the name.
DAV_VOLUME = f"shared {os.getpid()}"
failures = []
page_errors = []


def check(name, cond):
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        failures.append(name)


def shot(page, name):
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, name))


def propfind(url, pair=None):
    """The status a WebDAV client that is not this browser gets, with a
    (name, password) pair as Basic credentials or with none."""
    u = urlsplit(url)
    headers = {"Depth": "0"}
    if pair:
        token = base64.b64encode(":".join(pair).encode()).decode()
        headers["Authorization"] = f"Basic {token}"
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=10)
    c.request("PROPFIND", u.path, headers=headers)
    status = c.getresponse().status
    c.close()
    return status


def sign_in(page, name, password):
    pane = page.locator("#signInPane")
    pane.wait_for(state="visible", timeout=5000)
    pane.get_by_label("Username").fill(name)
    pane.get_by_label("Password").fill(password)
    pane.get_by_role("button", name="Sign in").click()


def user_menu(page):
    page.locator("#userMenu").click()
    page.wait_for_timeout(300)


def run_desktop(page):
    page.goto(f"{BASE}/")
    pane = page.locator("#signInPane")
    pane.wait_for(state="visible", timeout=8000)
    check(
        "signed out: the sign-in pane is all there is",
        not page.locator("#rail").is_visible()
        and not page.locator("#utilMode").is_visible()
        and not page.locator("#userMenu").is_visible(),
    )
    r = page.request.get(f"{BASE}/volumes")
    check("signed out: the API refuses", r.status == 401)
    shot(page, "sign-in.png")

    sign_in(page, ADMIN, "not the password")
    page.wait_for_timeout(600)
    check(
        "a wrong password says so and stays on the pane",
        "wrong username or password" in pane.inner_text() and pane.is_visible(),
    )

    sign_in(page, ADMIN, ADMIN_PW)
    pane.wait_for(state="hidden", timeout=8000)
    check(
        "signed in: the rail and the user menu appear",
        page.locator("#rail").is_visible()
        and ADMIN in page.locator("#userMenu").inner_text(),
    )

    # -- the Users page ----------------------------------------------------
    user_menu(page)
    page.get_by_role("link", name="Users").click()
    users = page.locator("#usersPage")
    users.wait_for(state="visible", timeout=5000)
    check("Users: the address says so", page.evaluate("location.hash") == "#/users")
    check(
        "Users: the configured admin is listed, and marked",
        "config file" in users.inner_text(),
    )
    for stale in users.locator("td.user-name", has_text="dana").all():
        del stale  # a rerun against the same data root: remove it first
        page.request.delete(f"{BASE}/users/dana", headers={"X-Aloelite": "1"})
        page.reload()
        users.wait_for(state="visible", timeout=5000)
    users.get_by_label("Username").fill("Dana")
    users.get_by_label("Password").fill("dana's first password")
    users.get_by_role("button", name="Add").click()
    users.locator("td.user-name", has_text="dana").wait_for(timeout=5000)
    check(
        "Users: an added user is listed in lower case",
        "dana" in users.locator("td.user-name").all_inner_texts(),
    )
    shot(page, "users-page.png")

    row = users.locator("tr", has_text="dana")
    row.get_by_role("button", name="Actions for dana").click()
    page.wait_for_timeout(300)
    page.get_by_role("link", name="Make admin").click()
    page.wait_for_timeout(800)
    check("Users: the role changes", "admin" in row.locator(".badge").inner_text())
    row.get_by_role("button", name="Actions for dana").click()
    page.wait_for_timeout(300)
    page.get_by_role("link", name="Remove admin role").click()
    page.wait_for_timeout(800)
    check(
        "Users: and changes back", row.locator(".badge").inner_text().strip() == "user"
    )

    # -- sign out, then in as the new user ---------------------------------
    user_menu(page)
    page.get_by_role("link", name="Sign out").click()
    pane.wait_for(state="visible", timeout=5000)
    check(
        "signed out again: the API refuses",
        page.request.get(f"{BASE}/volumes").status == 401,
    )

    sign_in(page, "dana", "dana's first password")
    pane.wait_for(state="hidden", timeout=8000)
    user_menu(page)
    check(
        "an ordinary user has no Users entry",
        not page.get_by_role("link", name="Users").is_visible()
        and page.get_by_role("link", name="Change password").is_visible(),
    )
    page.keyboard.press("Escape")
    page.goto(f"{BASE}/#/users")
    page.wait_for_timeout(800)
    check(
        "an ordinary user is not shown the Users page by its address",
        not page.locator("#usersPage").is_visible(),
    )

    # -- change own password -------------------------------------------------
    user_menu(page)
    page.get_by_role("link", name="Change password").click()
    pw = page.locator("#pwModal")
    pw.wait_for(state="visible", timeout=5000)
    pw.get_by_label("Current password").fill("dana's first password")
    pw.get_by_label("New password").fill("dana's second password")
    pw.get_by_role("button", name="Save").click()
    pw.wait_for(state="hidden", timeout=5000)
    check(
        "changing your own password keeps this browser signed in",
        page.request.get(f"{BASE}/volumes").status == 200,
    )

    page.reload()
    page.wait_for_selector("#userMenu", state="visible", timeout=8000)
    check(
        "a reload keeps the session",
        "dana" in page.locator("#userMenu").inner_text() and not pane.is_visible(),
    )

    # -- WebDAV for a plain volume, while sign-in is on ----------------------
    api = page.request
    vid = api.post(f"{BASE}/volumes", data={"name": DAV_VOLUME}, headers=H).json()["id"]
    r = api.put(f"{BASE}/volumes/{vid}/webdav", data={"enabled": True}, headers=H)
    check("the host serves WebDAV (ALOELITE_WEBDAV=1)", r.status == 200)
    page.reload()
    page.get_by_role("button", name=f"More actions for {DAV_VOLUME}").click()
    page.get_by_role("link", name="Info", exact=True).locator("visible=true").click()
    card = page.locator("#infoModal")
    card.locator("#infoDavUrl").wait_for(state="visible", timeout=5000)
    dav = card.locator("#infoDav")
    check(
        "WebDAV on a plain volume: the card names the sign-in, and no password",
        dav.get_by_text("Sign-in").is_visible()
        and card.locator("#infoDavUser").inner_text() == "Drive manager user"
        and not dav.get_by_text("Password").is_visible(),
    )
    url = card.locator("#infoDavUrl").inner_text()
    check("a WebDAV client without a sign-in is asked for one (401)", propfind(url) == 401)
    check(
        "and is served with the user's name and password (207)",
        propfind(url, ("dana", "dana's second password")) == 207,
    )
    shot(page, "webdav-sign-in-row.png")
    card.locator(".btn-close").click()
    card.wait_for(state="hidden", timeout=5000)

    user_menu(page)
    page.get_by_role("link", name="Sign out").click()
    pane.wait_for(state="visible", timeout=5000)


def run_phone(page):
    page.goto(f"{BASE}/")
    pane = page.locator("#signInPane")
    pane.wait_for(state="visible", timeout=8000)
    width = page.viewport_size["width"]
    box = pane.get_by_role("button", name="Sign in").bounding_box()
    check(
        "phone: the sign-in pane fits the screen",
        box["x"] >= 0
        and box["x"] + box["width"] <= width
        and page.evaluate("document.documentElement.scrollWidth") <= width,
    )
    shot(page, "phone-sign-in.png")
    sign_in(page, ADMIN, ADMIN_PW)
    pane.wait_for(state="hidden", timeout=8000)
    page.wait_for_timeout(800)
    # the rail opens by itself on a phone while no volume is open
    if page.locator("body.sidebar-open #rail").count():
        page.keyboard.press("Escape")
        page.wait_for_timeout(500)
    user_menu(page)
    link = page.get_by_role("link", name="Sign out")
    box = link.bounding_box()
    check(
        "phone: the user menu opens on-screen",
        link.is_visible() and box["x"] >= 0 and box["x"] + box["width"] <= width,
    )
    page.get_by_role("link", name="Users").click()
    page.locator("#usersPage").wait_for(state="visible", timeout=5000)
    check(
        "phone: the Users page does not scroll sideways",
        page.evaluate("document.documentElement.scrollWidth") <= width,
    )
    shot(page, "phone-users-page.png")


with sync_playwright() as pw:
    browser = pw.chromium.launch(**({"executable_path": CHROMIUM} if CHROMIUM else {}))
    for label, viewport, fn in (
        ("desktop", {"width": 1280, "height": 800}, run_desktop),
        ("phone", {"width": 390, "height": 760}, run_phone),
    ):
        print(f"-- {label}")
        ctx = browser.new_context(
            viewport=viewport, device_scale_factor=2 if SHOTS else 1
        )
        page = ctx.new_page()
        page.on("pageerror", lambda e: page_errors.append(e))
        try:
            fn(page)
        except Exception as exc:  # a broken locator must fail the run, not hide
            print("EXCEPTION:", str(exc)[:300])
            failures.append(f"{label}: exception")
        ctx.close()
    browser.close()

check("no uncaught page errors", not page_errors)
for e in page_errors[:8]:
    print("   ", str(e)[:160])

print("\n" + ("ALL PASS" if not failures else f"{len(failures)} FAILED: {failures}"))
sys.exit(1 if failures else 0)
# Copyright Michael Godfrey 2026 | aloecraft.org <michael@aloecraft.org>
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

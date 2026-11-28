"""Real-browser verification of the Events page.

Needs a drive manager with sign-in on, like `users_check.py`, because the
point of the page is who did what:

    ALOELITE_ADMIN_USER=root ALOELITE_ADMIN_PASSWORD='correct horse battery' \\
        ALOELITE_ROOT=/tmp/checkroot ALOELITE_API_PORT=8437 aloelite-web &
    python script/events_check.py       # CHROMIUM=/path/to/chrome to override

It attaches a volume in the page, then reads the history: the newest event
first with the user's name, the kind filter, a volume's own history from its
menu, more than one page, and the address surviving a reload. An ordinary
user is shown the page too. On a phone it checks that the rail's link closes
the drawer and that the page does not scroll sideways. `ui_check.py` covers
the page with sign-in off. Exit status is 0 only if every check passes.
"""

import os
import secrets
import sys

from playwright.sync_api import sync_playwright

BASE = os.environ.get("ALOELITE_BASE", "http://127.0.0.1:8437")
ADMIN = os.environ.get("ALOELITE_ADMIN_USER", "root")
ADMIN_PW = os.environ.get("ALOELITE_ADMIN_PASSWORD", "correct horse battery")
CHROMIUM = os.environ.get("CHROMIUM")
SHOTS = os.environ.get("ALOELITE_SHOTS")  # a directory: also save screenshots
PIN = "s3cret"
# more renames than one page holds, so there is a second page to turn to
RENAMES = 60
H = {"X-Aloelite": "1"}
failures = []
page_errors = []


def check(name, cond):
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        failures.append(name)


def shot(page, name):
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, name))


def sign_in(page, name, password):
    pane = page.locator("#signInPane")
    pane.wait_for(state="visible", timeout=8000)
    pane.get_by_label("Username").fill(name)
    pane.get_by_label("Password").fill(password)
    pane.get_by_role("button", name="Sign in").click()
    pane.wait_for(state="hidden", timeout=8000)


def rows(page):
    """The table as (who, what) pairs, top row first."""
    return page.evaluate(
        """() => [...document.querySelectorAll('#eventsPage tbody tr')].map(
            tr => [tr.children[1].innerText.trim(), tr.children[2].innerText.trim()])"""
    )


def wait_loaded(page):
    page.wait_for_function(
        "() => !document.querySelector('#eventsPage .spin')", timeout=8000
    )
    page.wait_for_timeout(250)


def run_desktop(page, name):
    page.goto(f"{BASE}/")
    sign_in(page, ADMIN, ADMIN_PW)
    made = {"name": name, "encrypted": True, "pin": PIN}
    r = page.request.post(f"{BASE}/volumes", data=made, headers=H)
    assert r.ok, r.text()
    vid = r.json()["id"]
    page.reload()

    # attach it the way a person does: open it, give the PIN
    rail = page.locator("#rail")
    vol = rail.locator(".rail-vol", has_text=name).first
    vol.locator(".rail-vol-open").click()
    pane = page.locator("#attachPane")
    pane.wait_for(state="visible", timeout=5000)
    pane.locator("input[type=password]").fill(PIN)
    pane.get_by_role("button", name="Attach").click()
    page.locator("#explorer").wait_for(state="visible", timeout=8000)

    # -- the page, from the rail --------------------------------------------
    rail.get_by_role("link", name="Events").click()
    events = page.locator("#eventsPage")
    events.wait_for(state="visible", timeout=5000)
    wait_loaded(page)
    check("Events: the address says so", page.evaluate("location.hash") == "#/events")
    check(
        "Events: the explorer steps aside",
        not page.locator("#explorer").is_visible(),
    )
    top = rows(page)
    check(
        "Events: the newest event is first, with who did it",
        top[:1] == [[ADMIN, f"attached volume {name}"]],
    )
    check(
        "Events: creating the volume and its drive are there too",
        [ADMIN, f"created volume {name} in drive {name}"] in top
        and [ADMIN, f"created drive {name}"] in top,
    )
    shot(page, "events-page.png")

    # -- one kind ------------------------------------------------------------
    page.locator("#evKind").select_option(label="Volume attached")
    wait_loaded(page)
    only = rows(page)
    check(
        "Events: the kind filter keeps only that kind",
        bool(only) and all(what.startswith("attached volume") for _, what in only),
    )
    page.locator("#evKind").select_option(label="Drive Manager started")
    wait_loaded(page)
    check(
        "Events: the manager's own start is in the history, with nobody's name",
        ["—", "the Drive Manager started"] in rows(page),
    )
    page.locator("#evKind").select_option("")
    wait_loaded(page)

    # -- more than one page --------------------------------------------------
    fid = next(
        f["id"]
        for f in page.request.get(f"{BASE}/filesystems").json()
        if any(v["id"] == vid for v in f["volumes"])
    )
    for i in range(RENAMES):
        r = page.request.patch(
            f"{BASE}/filesystems/{fid}",
            data={"display_name": f"{name}-{i}"},
            headers=H,
        )
        assert r.ok, r.text()
    events.get_by_role("button", name="Refresh events").click()
    wait_loaded(page)
    first = rows(page)
    older = page.locator("#evOlder")
    check(
        "Events: a full page offers Older, and Newer has nowhere to go",
        len(first) == 50
        and older.is_enabled()
        and not page.locator("#evNewer").is_enabled(),
    )
    older.click()
    wait_loaded(page)
    second = rows(page)
    check(
        "Events: Older shows the next events, none of them again",
        bool(second)
        and not {tuple(r) for r in first} & {tuple(r) for r in second}
        and "Page 2" in events.inner_text(),
    )
    page.locator("#evNewer").click()
    wait_loaded(page)
    check("Events: Newer goes back to the first page", rows(page) == first)

    # -- a volume's own history, from its menu -------------------------------
    vol.get_by_role("button", name=f"More actions for {name}").click()
    page.wait_for_timeout(300)
    vol.get_by_role("link", name="Events").click()
    wait_loaded(page)
    mine = rows(page)
    check(
        "Events: a volume's menu opens its own history",
        page.locator("#evVolume").input_value() == vid
        and [what for _, what in mine]
        == [f"attached volume {name}", f"created volume {name} in drive {name}"],
    )

    # -- the address survives a reload ---------------------------------------
    page.reload()
    events.wait_for(state="visible", timeout=8000)
    wait_loaded(page)
    check(
        "Events: a reload lands on the page again",
        page.evaluate("location.hash") == "#/events" and len(rows(page)) == 50,
    )
    events.get_by_role("link", name="Back to files").click()
    page.wait_for_timeout(600)
    check(
        "Events: Back to files returns to the explorer",
        not events.is_visible() and not page.evaluate("location.hash") == "#/events",
    )

    # -- everyone who can sign in sees it ------------------------------------
    user = f"{name}-reader"
    made = {"username": user, "password": "a reader's password"}
    assert page.request.post(f"{BASE}/users", data=made, headers=H).ok
    page.locator("#userMenu").click()
    page.wait_for_timeout(300)
    page.get_by_role("link", name="Sign out").click()
    sign_in(page, user, "a reader's password")
    page.goto(f"{BASE}/#/events")
    events.wait_for(state="visible", timeout=8000)
    wait_loaded(page)
    check(
        "Events: an ordinary user is shown the page, and their own sign-in",
        rows(page)[:1] == [[user, "signed in"]],
    )
    return vid


def run_phone(page, name):
    page.goto(f"{BASE}/")
    sign_in(page, ADMIN, ADMIN_PW)
    page.wait_for_timeout(800)
    rail = page.locator("#rail")
    if not rail.is_visible():  # it opens by itself while no volume is open
        page.get_by_role("button", name="Drives and volumes").click()
        page.wait_for_timeout(500)
    rail.get_by_role("link", name="Events").click()
    events = page.locator("#eventsPage")
    events.wait_for(state="visible", timeout=5000)
    wait_loaded(page)
    page.wait_for_timeout(500)
    width = page.viewport_size["width"]
    check("phone: the rail's link closes the drawer", not rail.is_visible())
    check(
        "phone: the Events page does not scroll sideways",
        page.evaluate("document.documentElement.scrollWidth") <= width
        and len(rows(page)) > 0,
    )
    box = page.locator("#evOlder").bounding_box()
    check(
        "phone: the pager is on-screen",
        box is not None and box["x"] >= 0 and box["x"] + box["width"] <= width,
    )
    shot(page, "phone-events-page.png")


def clean_up(request, name, vid):
    """Leave no volume or user behind; the events stay, as they should."""
    request.delete(f"{BASE}/users/{name}-reader", headers=H)
    if vid:
        request.delete(f"{BASE}/volumes/{vid}", headers=H)


with sync_playwright() as pw:
    browser = pw.chromium.launch(**({"executable_path": CHROMIUM} if CHROMIUM else {}))
    name = "ev" + secrets.token_hex(3)
    vid = None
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
            vid = fn(page, name) or vid
        except Exception as exc:  # a broken locator must fail the run, not hide
            print("EXCEPTION:", str(exc)[:300])
            failures.append(f"{label}: exception")
        if label == "phone":
            clean_up(page.request, name, vid)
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

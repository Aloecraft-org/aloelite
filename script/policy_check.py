"""Real-browser verification that the page does not offer what the host's
policy rules out.

It needs a drive manager with sign-in on, an empty data root, and this policy:

    ALOELITE_ADMIN_USER=root ALOELITE_ADMIN_PASSWORD='correct horse battery' \\
        ALOELITE_POLICY_CREATE_DRIVE=admins ALOELITE_POLICY_IMPORT_DRIVE=admins \\
        ALOELITE_POLICY_DOWNLOAD_DRIVE=nobody ALOELITE_POLICY_MAX_UPLOAD_SIZE=64K \\
        ALOELITE_POLICY_MAX_DRIVE_SIZE=1M ALOELITE_POLICY_VOLUME_SETTINGS=admins \\
        ALOELITE_ROOT=/tmp/checkroot ALOELITE_API_PORT=8437 aloelite-web &
    python script/policy_check.py       # CHROMIUM=/path/to/chrome to override

It walks an ordinary user and an admin through the same page: what the user
may not do is absent for them and present for the admin, what nobody may do
is absent for both, and an upload past the limit is stopped before it is sent.
A volume's Info card lets the admin change the volume's retention and shows
it to the user read-only.
It then fills the drive to the host's limit and checks that the page says why
the next upload is refused.
On a phone it checks the same menus inside the rail's drawer.
Exit status is 0 only if every check passes.
"""

import os
import sys

from playwright.sync_api import sync_playwright

BASE = os.environ.get("ALOELITE_BASE", "http://127.0.0.1:8437")
ADMIN = os.environ.get("ALOELITE_ADMIN_USER", "root")
ADMIN_PW = os.environ.get("ALOELITE_ADMIN_PASSWORD", "correct horse battery")
USER, USER_PW = "sam", "sam's own password"
CHROMIUM = os.environ.get("CHROMIUM")
SHOTS = os.environ.get("ALOELITE_SHOTS")  # a directory: also save screenshots
H = {"X-Aloelite": "1"}
DRIVE_LIMIT = "Drive limit: 1.0 MB"  # as the page writes a size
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
    page.wait_for_timeout(600)


def sign_out(page):
    page.locator("#userMenu").click()
    page.wait_for_timeout(300)
    page.get_by_role("link", name="Sign out").click()
    page.locator("#signInPane").wait_for(state="visible", timeout=5000)


def new_menu(page):
    """Open "+ New" and return what it offers."""
    page.locator("#newMenu").click()
    page.wait_for_timeout(300)
    menu = page.locator("#newMenu + .dropdown-menu")
    return [
        t.strip() for t in menu.locator("a:visible, label:visible").all_inner_texts()
    ]


def to_drive(page):
    """Out of the open volume, whose tree is that volume alone, to its drive:
    the tree then has the drive's row and every volume in it."""
    page.locator("#tree .rail-back:visible").click()
    page.locator("#volumesPane").wait_for(state="visible", timeout=5000)


def open_info(page, name):
    """A volume's three-dot menu, then Info; returns the card."""
    menu = page.get_by_role("button", name=f"More actions for {name}", exact=True)
    if not menu.is_visible():
        to_drive(page)  # the page is inside another volume
    menu.click()
    page.wait_for_timeout(300)
    page.locator("#rail .dropdown-menu.show").get_by_role("link", name="Info").click()
    card = page.locator("#infoModal")
    card.locator("#infoProps").wait_for(state="visible", timeout=5000)
    page.wait_for_timeout(400)
    return card


def close_info(page):
    page.locator("#infoModal .btn-close").click()
    page.locator("#infoModal").wait_for(state="hidden", timeout=5000)


def run_desktop(page):
    page.goto(f"{BASE}/")
    sign_in(page, ADMIN, ADMIN_PW)
    r = page.request.get(f"{BASE}/policy")
    policy = r.json()
    check(
        "the host runs the policy this check is written for",
        policy["create_drive"]["who"] == "admins"
        and policy["import_drive"]["who"] == "admins"
        and policy["download_drive"]["who"] == "nobody"
        and policy["max_upload_size"] == 65536
        and policy["max_drive_size"] == 1 << 20
        and policy["volume_settings"]["who"] == "admins",
    )
    check(
        "the data root starts empty",
        page.request.get(f"{BASE}/filesystems").json() == [],
    )
    page.request.delete(f"{BASE}/users/{USER}", headers=H)  # a rerun: start again
    r = page.request.post(
        f"{BASE}/users", headers=H, data={"username": USER, "password": USER_PW}
    )
    check("an ordinary user exists", r.status == 201)
    sign_out(page)

    # -- a user, on a host with no drive yet ---------------------------------
    sign_in(page, USER, USER_PW)
    check(
        "user, no drive: the page says drive creation is for admins",
        "Drive creation: admins only" in page.locator("#noCreate").inner_text()
        and not page.locator("#firstDrive").is_visible(),
    )
    items = new_menu(page)
    check(
        "user, no drive: + New offers no drive, no volume and no import",
        not {"New drive", "New volume", "Import a drive"} & set(items),
    )
    page.keyboard.press("Escape")
    shot(page, "policy-user-empty.png")
    sign_out(page)

    # -- the admin creates the first drive ----------------------------------
    sign_in(page, ADMIN, ADMIN_PW)
    items = new_menu(page)
    check(
        "admin, no drive: + New offers a drive and an import, and no volume yet",
        "New drive" in items and "Import a drive" in items and "New volume" not in items,
    )
    page.get_by_role("link", name="New drive").click()
    drive = page.locator("#driveModal")
    drive.wait_for(state="visible", timeout=5000)
    page.wait_for_timeout(400)
    drive.locator("#ndName").fill("plans")
    drive.locator("#ndVolumes .vt-name").fill("plans")
    drive.get_by_role("button", name="Create drive").click()
    drive.wait_for(state="hidden", timeout=8000)
    page.locator("#explorer").wait_for(state="visible", timeout=8000)
    check(
        "admin: the first drive is created, with its volume",
        [
            (f["display_name"], [v["name"] for v in f["volumes"]])
            for f in page.request.get(f"{BASE}/filesystems").json()
        ]
        == [("plans", ["plans"])],
    )
    to_drive(page)
    page.get_by_role("button", name="Actions for plans", exact=True).click()
    page.wait_for_timeout(300)
    check(
        "admin: nobody may download a drive, so the drive's menu has no entry for it",
        page.get_by_role("link", name="Rename the drive").is_visible()
        and not page.get_by_role("link", name="Download the drive").is_visible(),
    )
    page.keyboard.press("Escape")
    shot(page, "policy-admin.png")
    card = open_info(page, "plans")
    check(
        "admin: the Info card has the retention form",
        card.locator("#infoKeep").is_visible()
        and not card.locator("#infoKeeps").is_visible(),
    )
    close_info(page)
    sign_out(page)

    # -- the user again, now that a drive exists ------------------------------
    sign_in(page, USER, USER_PW)
    items = new_menu(page)
    check(
        "user: + New offers a volume (into the drive there is), no drive and no import",
        "New volume" in items and not {"New drive", "Import a drive"} & set(items),
    )
    page.get_by_role("link", name="New volume").click()
    dialog = page.locator("#createModal")
    dialog.wait_for(state="visible", timeout=5000)
    page.wait_for_timeout(400)
    options = dialog.locator("#newDrive option").all_inner_texts()
    check(
        "user: the dialog offers the drive, and not a new one",
        options == ["plans"] and dialog.locator("#newDrive").input_value() != "",
    )
    dialog.locator("#newName").fill("notes")
    dialog.get_by_role("button", name="Create & open").click()
    dialog.wait_for(state="hidden", timeout=8000)
    page.locator("#explorer").wait_for(state="visible", timeout=8000)
    drives = page.request.get(f"{BASE}/filesystems").json()
    check(
        "user: the volume joins the existing drive",
        len(drives) == 1
        and sorted(v["name"] for v in drives[0]["volumes"]) == ["notes", "plans"],
    )
    shot(page, "policy-user.png")
    card = open_info(page, "notes")
    check(
        "user: the Info card shows retention read-only and has no form",
        card.locator("#infoKeeps dd").all_inner_texts() == ["All", "Latest 1"]
        and not card.locator("#infoKeep").is_visible()
        and card.locator("#infoFree").is_visible(),
    )
    shot(page, "policy-user-info.png")
    close_info(page)

    # -- the largest upload ------------------------------------------------
    sent = []
    page.on(
        "request", lambda q: sent.append(q.url) if "/files/upload" in q.url else None
    )
    upload = page.locator('#newMenu + .dropdown-menu input[type="file"][multiple]')
    upload.set_input_files(
        {
            "name": "big.bin",
            "mimeType": "application/octet-stream",
            "buffer": b"x" * 200_000,
        }
    )
    page.wait_for_timeout(800)
    toast = page.locator(".toast, [role=status], [aria-live]").all_inner_texts()
    check(
        "an upload past the limit is not sent, and the page says why",
        not sent and any("at most in one upload" in t for t in toast),
    )
    shot(page, "policy-too-large.png")
    upload.set_input_files(
        {"name": "small.txt", "mimeType": "text/plain", "buffer": b"fits"}
    )
    # an entry's name is in the page once per layout; one of them is shown
    page.locator("#explorer .exp-name:visible", has_text="small.txt").first.wait_for(
        timeout=8000
    )
    check("an upload inside the limit goes through", len(sent) == 1)
    names = [
        e["name"]
        for e in page.request.get(
            f"{BASE}/volumes/{[v for v in drives[0]['volumes'] if v['name'] == 'notes'][0]['id']}/files?path=/"
        ).json()
    ]
    check("only the file that fits is in the volume", names == ["small.txt"])

    # -- the largest drive -------------------------------------------------
    to_drive(page)
    page.get_by_role("button", name="Actions for plans", exact=True).click()
    page.wait_for_timeout(300)
    check(
        "the drive's menu says how large the host lets a drive grow",
        page.locator("#rail .dropdown-menu").get_by_text(DRIVE_LIMIT).is_visible(),
    )
    page.keyboard.press("Escape")
    # back into the volume: Upload files acts on the open folder
    page.locator("#volumesPane .exp-folder-open", has_text="notes").click()
    page.locator("#explorer").wait_for(state="visible", timeout=8000)
    notes = [v for v in drives[0]["volumes"] if v["name"] == "notes"][0]["id"]
    status, n = 201, 0
    while status == 201 and n < 40:  # noise: the same bytes twice are stored once
        status = page.request.post(
            f"{BASE}/volumes/{notes}/files/upload?path=/",
            headers=H,
            multipart={
                "file": {
                    "name": f"fill-{n}.bin",
                    "mimeType": "application/octet-stream",
                    "buffer": os.urandom(60_000),
                }
            },
        ).status
        n += 1
    check("the drive fills at the host's limit", status == 507 and n > 5)
    upload.set_input_files(
        {
            "name": "late.bin",
            "mimeType": "application/octet-stream",
            "buffer": os.urandom(60_000),
        }
    )
    page.wait_for_timeout(1200)
    toast = page.locator(".toast, [role=status], [aria-live]").all_inner_texts()
    check(
        "an upload the drive has no room for is refused, and the page says why",
        any("the drive is full: this host limits a drive to 1 MiB" in t for t in toast),
    )
    names = [
        e["name"]
        for e in page.request.get(f"{BASE}/volumes/{notes}/files?path=/").json()
    ]
    check(
        "nothing of a refused upload is listed",
        "late.bin" not in names and f"fill-{n - 1}.bin" not in names,
    )
    shot(page, "policy-drive-full.png")


def run_phone(page):
    """After run_desktop: one drive, two volumes, and the user exists."""
    page.goto(f"{BASE}/")
    sign_in(page, USER, USER_PW)
    width = page.viewport_size["width"]
    if not page.locator("body.sidebar-open #rail").count():  # it opens by itself with no volume open
        page.get_by_role("button", name="Show drives and volumes").click()
    page.locator("body.sidebar-open #rail").wait_for(timeout=5000)
    page.wait_for_timeout(400)
    items = new_menu(page)
    box = page.locator("#newMenu + .dropdown-menu").bounding_box()
    check(
        "phone: + New in the drawer offers a volume and no import, on-screen",
        "New volume" in items
        and "Import a drive" not in items
        and box["x"] >= 0
        and box["x"] + box["width"] <= width,
    )
    page.keyboard.press("Escape")
    page.get_by_role("button", name="Actions for plans", exact=True).click()
    page.wait_for_timeout(300)
    check(
        "phone: the drive's menu has no download",
        page.get_by_role("link", name="Rename the drive").is_visible()
        and not page.get_by_role("link", name="Download the drive").is_visible(),
    )
    box = page.locator("#rail .dropdown-menu").get_by_text(DRIVE_LIMIT).bounding_box()
    check(
        "phone: the drive's menu says how large a drive may grow, on-screen",
        box is not None and box["x"] >= 0 and box["x"] + box["width"] <= width,
    )
    check(
        "phone: nothing scrolls sideways",
        page.evaluate("document.documentElement.scrollWidth") <= width,
    )
    shot(page, "phone-policy-user.png")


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

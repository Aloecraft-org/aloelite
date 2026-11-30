"""Real-browser verification of a volume's Info card and of the chunk size
chosen when a volume is created.

It needs a drive manager with sign-in off, an empty data root, and:

    ALOELITE_POLICY_MAX_DRIVE_SIZE=2M ALOELITE_POLICY_CHUNK_SIZE_MAX=4M \\
        ALOELITE_ROOT=/tmp/checkroot ALOELITE_API_PORT=8437 aloelite-web &
    python script/info_check.py         # CHROMIUM=/path/to/chrome to override

It creates a volume with a chunk size from the dialog, opens its Info card
from the three-dot menu, changes the volume's retention, frees up the space
of a deleted file, and changes an encrypted volume's PIN. On a phone it
opens the same card from the rail's drawer and checks that it fits.
Exit status is 0 only if every check passes.
"""

import os
import sys

from playwright.sync_api import sync_playwright

BASE = os.environ.get("ALOELITE_BASE", "http://127.0.0.1:8437")
CHROMIUM = os.environ.get("CHROMIUM")
SHOTS = os.environ.get("ALOELITE_SHOTS")  # a directory: also save screenshots
H = {"X-Aloelite": "1"}
PIN, NEW_PIN = "s3cret", "n3w-pin"
failures = []
page_errors = []


def check(name, cond):
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        failures.append(name)


def shot(page, name):
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, name))


def volume_id(page, name):
    for v in page.request.get(f"{BASE}/volumes").json():
        if v["name"] == name:
            return v["id"]
    return None


def info_of(page, name):
    return page.request.get(f"{BASE}/volumes/{volume_id(page, name)}/info").json()


def open_info(page, name):
    """A volume's three-dot menu, then Info; returns the card."""
    menu = page.get_by_role("button", name=f"More actions for {name}", exact=True)
    if not menu.is_visible():
        # the page is inside another volume, whose tree is that volume alone:
        # up to the drive, where its volumes are
        page.locator("#tree .rail-back:visible").click()
        menu.wait_for(state="visible", timeout=5000)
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
    page.wait_for_timeout(800)
    policy = page.request.get(f"{BASE}/policy").json()
    check(
        "the host runs the policy this check is written for",
        policy["max_drive_size"] == 2 << 20
        and policy["chunk_size"] == {"min": 4096, "max": 4 << 20, "default": 1 << 20},
    )
    check(
        "the data root starts empty",
        page.request.get(f"{BASE}/filesystems").json() == [],
    )

    # -- a chunk size, chosen when the volume is created ---------------------
    # The first volume comes with its drive: "New drive", whose table of
    # volumes starts with one, and whose chunk size is under "Advanced".
    page.locator("#newMenu").click()
    page.wait_for_timeout(300)
    page.get_by_role("link", name="New drive").click()
    dialog = page.locator("#driveModal")
    dialog.wait_for(state="visible", timeout=5000)
    page.wait_for_timeout(400)
    check(
        "New drive starts with one volume, main",
        [i.input_value() for i in dialog.locator("#ndVolumes .vt-name").all()] == ["main"],
    )
    check("chunk size is out of sight until Advanced", not dialog.locator("#ndChunk").is_visible())
    dialog.get_by_role("button", name="Advanced").click()
    sizes = [t.strip() for t in dialog.locator("#ndChunk option").all_inner_texts()]
    check(
        "New drive offers the sizes inside the host's range, the default marked",
        sizes == ["4.0 KB", "16.0 KB", "64.0 KB", "256.0 KB", "1.0 MB (default)", "4.0 MB"]
        and dialog.locator("#ndChunk").input_value() == str(1 << 20),
    )
    dialog.locator("#ndName").fill("db")
    dialog.locator("#ndVolumes .vt-name").fill("db")
    dialog.locator("#ndChunk").select_option(str(64 << 10))
    shot(page, "new-drive-chunk-size.png")
    dialog.get_by_role("button", name="Create drive").click()
    dialog.wait_for(state="hidden", timeout=8000)
    page.wait_for_timeout(600)
    check("the volume has the chunk size chosen", info_of(page, "db")["chunk_size"] == 64 << 10)

    # -- the card ------------------------------------------------------------
    card = open_info(page, "db")
    props = card.locator("#infoProps").inner_text()
    check(
        "Info says what the volume is: drive, encryption, chunk size",
        "db" in props and "Not encrypted" in props and "64.0 KB" in props
        and card.locator("#infoModalLabel").inner_text() == "db",
    )
    check(
        "a volume keeps every version until told otherwise, and Save waits for a change",
        card.locator("#infoVersions").input_value() == "all"
        and card.locator("#infoDeleted").input_value() == "n"
        and card.locator("#infoDeletedN").input_value() == "1"
        and card.locator("#infoSaveBtn").is_disabled(),
    )
    # the card is labels and values, not sentences ("wording" in ui-spec.yaml)
    check(
        "the card's text is labels: a noun for each heading, a word for each choice",
        card.locator(".info-head:visible").all_inner_texts() == ["RETENTION", "SPACE"]
        and card.locator("#infoVersions option").all_inner_texts() == ["All", "Latest"]
        and card.locator("#infoDeleted option").all_inner_texts() == ["All", "Latest", "None"]
        and card.locator("#infoProps dd").nth(3).inner_text() == "64.0 KB",
    )
    shot(page, "info-card.png")
    close_info(page)

    # a file takes most of the drive, and deleting it gives nothing back
    vid = volume_id(page, "db")

    def upload(name):
        # noise, and new noise each time: a chunk already stored takes no room
        noise = os.urandom((1 << 20) + (300 << 10))
        return page.request.post(
            f"{BASE}/volumes/{vid}/files/upload?path=/",
            headers=H,
            multipart={"file": {"name": name, "mimeType": "application/octet-stream", "buffer": noise}},
        ).status

    check("a file that fits is stored", upload("a.bin") < 300)
    page.request.delete(f"{BASE}/volumes/{vid}/files?path=/a.bin", headers=H)
    check("its room is still taken once it is deleted", upload("b.bin") == 507)

    card = open_info(page, "db")
    card.locator("#infoDeleted").select_option("none")
    card.locator("#infoVersions").select_option("n")
    card.locator("#infoVersionsN").fill("3")
    card.locator("#infoSaveBtn").click()
    page.get_by_text("Retention saved").wait_for(timeout=5000)
    info = info_of(page, "db")
    check(
        "saving changes the volume's retention",
        (info["retention"], info["retention_on_delete"]) == (3, 0)
        and card.locator("#infoSaveBtn").is_disabled(),
    )
    card.locator("#infoFree").click()
    card.locator("#infoFreeYes").wait_for(state="visible", timeout=5000)
    check(
        "freeing up space asks once more, because it cannot be undone",
        card.locator("#infoFreeYes").is_visible() and not card.locator("#infoFree").is_visible(),
    )
    card.locator("#infoFreeYes").click()
    card.locator("#infoFreed").wait_for(state="visible", timeout=8000)
    freed = card.locator("#infoFreed").inner_text()
    check("the card says how much was freed", freed.startswith("Freed 1.") and "MB" in freed)
    shot(page, "info-card-freed.png")
    check("and the upload that was refused now fits", upload("b.bin") < 300)
    close_info(page)

    # -- an encrypted volume: its PIN ----------------------------------------
    fid = page.request.get(f"{BASE}/filesystems").json()[0]["id"]
    r = page.request.post(
        f"{BASE}/volumes",
        headers=H,
        data={"name": "vault", "encrypted": True, "pin": PIN, "fs_id": fid},
    )
    check("an encrypted volume joins the drive", r.status == 201)
    page.reload()
    page.wait_for_timeout(900)
    card = open_info(page, "vault")
    check(
        "not attached here: retention is read-only, with no form and no freeing",
        card.locator("#infoKeeps dd").all_inner_texts() == ["All", "Latest 1"]
        and "Attach the volume" in card.locator("#infoKeeps").inner_text()
        and not card.locator("#infoKeep").is_visible()
        and not card.locator("#infoFree").is_visible()
        and "Encrypted" in card.locator("#infoProps").inner_text(),
    )
    card.locator("#infoPinBtn").click()
    card.locator("#infoPinCur").fill("wrong")
    card.locator("#infoPinNew").fill(NEW_PIN)
    card.locator("#infoPinNew2").fill(NEW_PIN)
    card.locator("#infoPinSave").click()
    card.get_by_text("the current PIN is wrong").wait_for(timeout=8000)
    check("a wrong current PIN changes nothing, and the card says why", True)
    card.locator("#infoPinCur").fill(PIN)
    card.locator("#infoPinSave").click()
    page.get_by_text("PIN changed", exact=True).wait_for(timeout=8000)
    vault = volume_id(page, "vault")
    old = page.request.post(f"{BASE}/volumes/{vault}/mount", headers=H, data={"mode": "direct", "pin": PIN})
    new = page.request.post(f"{BASE}/volumes/{vault}/mount", headers=H, data={"mode": "direct", "pin": NEW_PIN})
    check("the next attach needs the new PIN", old.status == 400 and new.status == 200)
    shot(page, "info-card-pin.png")


def run_phone(page):
    """After run_desktop: one drive holding db and vault."""
    page.goto(f"{BASE}/")
    page.wait_for_timeout(800)
    width, height = page.viewport_size["width"], page.viewport_size["height"]
    if not page.locator("body.sidebar-open #rail").count():  # it opens by itself with no volume open
        page.get_by_role("button", name="Show drives and volumes").click()
    page.locator("body.sidebar-open #rail").wait_for(timeout=5000)
    page.wait_for_timeout(400)
    card = open_info(page, "db")
    box = card.locator(".modal-content").bounding_box()
    check(
        "phone: the Info card opens from the drawer and fits the screen",
        box["x"] >= 0 and box["x"] + box["width"] <= width and box["height"] <= height,
    )
    card.locator("#infoDeleted").select_option("n")
    card.locator("#infoDeletedN").fill("2")
    save = card.locator("#infoSaveBtn")
    save.scroll_into_view_if_needed()
    sbox = save.bounding_box()
    check(
        "phone: Save can be reached and is on-screen",
        save.is_enabled() and sbox["x"] >= 0 and sbox["x"] + sbox["width"] <= width,
    )
    shot(page, "phone-info-card.png")
    save.click()
    page.get_by_text("Retention saved").wait_for(timeout=5000)
    check("phone: the change is saved", info_of(page, "db")["retention_on_delete"] == 2)
    free = card.locator("#infoFree")
    free.scroll_into_view_if_needed()
    fbox = free.bounding_box()
    check(
        "phone: Free up space can be reached and is on-screen",
        fbox["x"] >= 0 and fbox["x"] + fbox["width"] <= width,
    )
    check(
        "phone: nothing scrolls sideways",
        page.evaluate("document.documentElement.scrollWidth") <= width,
    )
    close_info(page)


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

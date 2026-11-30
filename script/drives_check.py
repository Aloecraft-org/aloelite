"""Real-browser verification of drives on the page: making one with its
volumes, the three places the page can be in, the folder bar, Pinned and
Recent, and the two deletions.

It needs a drive manager with sign-in off:

    ALOELITE_ROOT=/tmp/checkroot ALOELITE_API_PORT=8437 aloelite-web &
    python script/drives_check.py       # CHROMIUM=/path/to/chrome to override

It makes a drive of its own and deletes it at the end, so the data root need
not be empty: CI runs it after webdav_check.py, against the same manager.

What it holds the page to (manager/ui-spec.yaml: location, drives,
shortcuts):
  - "New drive" starts with one volume, main; "Create drive" needs a volume;
    the Encrypted column is a padlock with a tooltip; chunk size is under
    Advanced.
  - The page is in one place: every drive, one drive (its address is
    #/d/<id>, and a reload lands there), one volume. The tree shows what is
    inside that place and nothing beside it.
  - A folder's folders are a bar above its files, in the list and the grid.
  - A pinned folder and a previewed file are in the rail's two lists, which
    fold and stay folded over a reload.
  - Deleting a drive's last volume leaves the drive, empty. "Delete the
    drive" removes it.
Exit status is 0 only if every check passes.
"""

import os
import sys

from playwright.sync_api import sync_playwright

BASE = os.environ.get("ALOELITE_BASE", "http://127.0.0.1:8437")
CHROMIUM = os.environ.get("CHROMIUM")
SHOTS = os.environ.get("ALOELITE_SHOTS")  # a directory: also save screenshots
H = {"X-Aloelite": "1"}
DRIVE = "Trip 2026"
FIRST, SECOND = "main", "diary"  # FIRST is what the dialog starts with
PIN = "s3cret"
FOLDERS = ["day 1", "day 2", "maps"]
FILE = "packing.txt"
failures = []
page_errors = []


def check(name, cond):
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        failures.append(name)


def settles(page, cond, timeout=5.0):
    """Whether cond() comes true within the timeout. What a click changes is
    drawn a moment after it: a check that reads the page straight after the
    click reads it as it was."""
    waited = 0.0
    while not cond():
        if waited >= timeout:
            return False
        page.wait_for_timeout(50)
        waited += 0.05
    return True


def shot(page, name):
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, name))


def watch(page):
    page.on("pageerror", lambda e: page_errors.append(str(e)))
    page.on(
        "console",
        lambda m: page_errors.append(m.text) if m.type == "error" and "Alpine" in m.text else None,
    )


def drive_of(page):
    """The check's drive as GET /filesystems has it, or None."""
    drives = page.request.get(f"{BASE}/filesystems").json()
    return next((f for f in drives if f["display_name"] == DRIVE), None)


def crumbs(page):
    return [t.strip() for t in page.locator("#crumbs .breadcrumb-item > a:visible").all_inner_texts()]


def tree_volumes(page):
    return [t.strip() for t in page.locator("#tree .rail-vol:visible .rail-vol-name").all_inner_texts()]


def bar(page):
    return [t.strip() for t in page.locator("#expFolders .exp-name:visible").all_inner_texts()]


def files(page):
    return [t.strip() for t in page.locator("#explorer .exp-row .exp-name:visible").all_inner_texts()]


def group(page, key):
    return page.locator(f'#railShortcuts [data-group="{key}"]')


def listed(page, key):
    """The names under Pinned or Recent that are in the check's drive."""
    items = group(page, key).locator(".rail-item-open", has_text=DRIVE)
    return items.locator(".rail-item-name").all_inner_texts()


def delete_volume(page, name):
    page.get_by_role("button", name=f"More actions for {name}", exact=True).click()
    page.locator("#rail .dropdown-menu.show").get_by_role("link", name="Delete").click()
    page.locator("#delModal").wait_for(state="visible", timeout=5000)
    says = page.locator("#delModal .modal-body").inner_text()
    page.locator("#delModal .btn-danger").click()
    page.locator("#delModal").wait_for(state="hidden", timeout=8000)
    return says


def run_desktop(page):
    page.goto(BASE + "/")
    page.locator("#drivesPane").wait_for(state="visible", timeout=8000)
    check("the check's drive is not there yet", drive_of(page) is None)

    # -- New drive -----------------------------------------------------------
    page.locator("#newMenu").click()
    page.locator("#newMenu + .dropdown-menu").get_by_role("link", name="New drive").click()
    dialog = page.locator("#driveModal")
    dialog.wait_for(state="visible", timeout=5000)
    dialog.locator("#ndName").wait_for(state="visible")
    page.wait_for_function("document.activeElement && document.activeElement.id === 'ndName'")
    names = dialog.locator("#ndVolumes .vt-name")
    check("New drive starts with one volume, main", [i.input_value() for i in names.all()] == [FIRST])
    lock = dialog.locator("#ndVolumes th.vt-enc")
    lock.hover()
    page.locator(".tooltip.show").wait_for(timeout=5000)
    check(
        "the Encrypted column is a padlock that says so",
        page.locator(".tooltip.show").inner_text().strip() == "Encrypted"
        and lock.get_attribute("aria-label") == "Encrypted",
    )
    check("chunk size is under Advanced", not dialog.locator("#ndChunk").is_visible())
    create = dialog.get_by_role("button", name="Create drive")
    dialog.locator("#ndVolumes .vt-x").click()
    check("without a volume, Create drive is disabled", settles(page, create.is_disabled))
    dialog.locator(".vt-add").click()
    names.nth(0).fill(FIRST)
    dialog.locator(".vt-add").click()
    names.nth(1).fill(SECOND)
    second = dialog.locator("#ndVolumes tbody").nth(1)
    second.locator("input[type=checkbox]").check()
    second.locator("input[type=password]").nth(0).fill(PIN)
    second.locator("input[type=password]").nth(1).fill(PIN)
    dialog.locator("#ndName").fill(DRIVE)
    check("with volumes, Create drive is offered", settles(page, create.is_enabled))
    shot(page, "drives-new-drive.png")
    create.click()
    dialog.wait_for(state="hidden", timeout=8000)

    # -- inside the drive ----------------------------------------------------
    page.locator("#volumesPane .exp-folder").first.wait_for(timeout=8000)
    made = drive_of(page)
    check(
        "the drive is made with both volumes, one encrypted",
        made is not None and [(v["name"], v["encrypted"]) for v in made["volumes"]] == [(FIRST, False), (SECOND, True)],
    )
    fid = made["id"]
    check("several volumes: the page is inside the drive", page.evaluate("location.hash") == f"#/d/{fid}")
    check("the breadcrumb says so", crumbs(page) == ["Drives", DRIVE])
    check(
        "the tree is that drive and its volumes",
        page.locator("#tree .rail-fs:visible").count() == 1 and tree_volumes(page) == [FIRST, SECOND],
    )
    shot(page, "drives-in-drive.png")
    page.reload()
    page.locator("#volumesPane .exp-folder").first.wait_for(timeout=8000)
    check("a reload lands in the drive", crumbs(page) == ["Drives", DRIVE])

    # -- inside a volume: the folder bar ---------------------------------------
    page.locator("#volumesPane .exp-folder-open", has_text=FIRST).click()
    page.locator("#explorer").wait_for(state="visible", timeout=8000)
    vid = next(v["id"] for v in made["volumes"] if v["name"] == FIRST)
    for name in FOLDERS:
        page.request.post(f"{BASE}/volumes/{vid}/files/mkdir", params={"path": "/" + name}, headers=H)
    page.request.post(
        f"{BASE}/volumes/{vid}/files/upload",
        params={"path": "/"},
        headers=H,
        multipart={"file": {"name": FILE, "mimeType": "text/plain", "buffer": b"socks\n"}},
    )
    page.get_by_role("button", name="Reload this folder").click()
    page.locator("#expFolders .exp-folder").first.wait_for(timeout=8000)
    check("the folders are a bar above the files", bar(page) == FOLDERS)
    check("the files below it are files only", files(page) == [FILE])
    check("the breadcrumb goes down to the volume", crumbs(page) == ["Drives", DRIVE, FIRST])
    check(
        "the tree is that volume and its top-level folders",
        settles(page, lambda: page.locator("#tree .rail-folder:visible .rail-vol-name").all_inner_texts() == FOLDERS)
        and tree_volumes(page) == [FIRST]
        and not page.locator("#tree .rail-fs:visible").count(),
    )
    shot(page, "drives-volume-list.png")
    page.get_by_role("button", name="grid", exact=True).click()
    page.locator("#explorer .exp-grid, #explorer .exp-tile").first.wait_for(timeout=5000)
    check("the grid has the same bar", bar(page) == FOLDERS)
    shot(page, "drives-volume-grid.png")
    page.get_by_role("button", name="list", exact=True).click()

    # -- Pinned and Recent -----------------------------------------------------
    check("nothing of a new drive is pinned or recent", listed(page, "pinned") + listed(page, "recent") == [])
    page.get_by_role("button", name=f"Actions for {FOLDERS[2]}", exact=True).click()
    page.locator(".dropdown-menu.show").get_by_role("link", name="Pin", exact=True).click()
    pinned = group(page, "pinned")
    pinned.locator(".rail-item").first.wait_for(timeout=5000)
    check("a pinned folder is under Pinned", listed(page, "pinned") == [FOLDERS[2]])
    page.locator("#explorer .exp-row a:visible", has_text=FILE).first.click()
    page.locator("#pvModal").wait_for(state="visible", timeout=8000)
    page.locator("#pvModal .btn-close").click()
    page.locator("#pvModal").wait_for(state="hidden", timeout=8000)
    recent = group(page, "recent")
    recent.locator(".rail-item").first.wait_for(timeout=5000)
    check("a previewed file is under Recent", listed(page, "recent") == [FILE])
    shot(page, "drives-pinned-recent.png")
    pinned.locator(".rail-group-head").click()
    check("a list folds", settles(page, lambda: not pinned.locator(".rail-item").first.is_visible()))
    page.reload()
    page.locator("#explorer").wait_for(state="visible", timeout=8000)
    pinned.locator(".rail-group-head").wait_for(timeout=8000)
    check(
        "and is still folded after a reload, the other still open",
        settles(page, lambda: recent.locator(".rail-item").first.is_visible())
        and not pinned.locator(".rail-item").first.is_visible(),
    )
    pinned.locator(".rail-group-head").click()
    page.locator("#crumbs").get_by_role("link", name="Drives").click()
    page.locator("#drivesPane").wait_for(state="visible", timeout=5000)
    pinned.locator(".rail-item-open", has_text=DRIVE).click()
    page.locator("#explorer").wait_for(state="visible", timeout=8000)
    page.wait_for_function("location.hash.endsWith('/maps')")
    check("a pinned folder opens from anywhere", crumbs(page) == ["Drives", DRIVE, FIRST, FOLDERS[2]])

    # -- the breadcrumb changes the volume without going up ----------------------
    page.get_by_role("button", name="Other volumes").click()
    page.locator(".dropdown-menu.show").get_by_role("link", name=SECOND).click()
    page.locator("#attachPane").wait_for(state="visible", timeout=8000)
    check("an encrypted volume asks for its PIN in the page", crumbs(page)[:2] == ["Drives", DRIVE])
    page.locator("#attachPane input[type=password]").fill(PIN)
    page.locator("#attachPane").get_by_role("button", name="Attach").click()
    page.locator("#explorer").wait_for(state="visible", timeout=8000)
    check("and opens with it", crumbs(page) == ["Drives", DRIVE, SECOND])

    # -- the last volume goes, the drive stays -----------------------------------
    page.locator("#tree .rail-back:visible").click()
    page.locator("#volumesPane").wait_for(state="visible", timeout=5000)
    says = delete_volume(page, SECOND)
    check("deleting a volume says its drive stays", "Its drive stays." in says)
    page.locator("#volumesPane .exp-folder").nth(1).wait_for(state="detached", timeout=8000)
    delete_volume(page, FIRST)
    page.locator("#volumesPane .loc-empty").wait_for(state="visible", timeout=8000)
    left = drive_of(page)
    check("the drive is still there, empty", left is not None and left["volumes"] == [])
    check(
        "the page is in it, and says No volumes",
        crumbs(page) == ["Drives", DRIVE] and "No volumes" in page.locator("#volumesPane").inner_text(),
    )
    check(
        "what was pinned or recent in a deleted volume is gone",
        settles(page, lambda: listed(page, "pinned") + listed(page, "recent") == []),
    )
    shot(page, "drives-empty-drive.png")

    # -- Delete the drive --------------------------------------------------------
    page.get_by_role("button", name=f"Actions for {DRIVE}", exact=True).click()
    page.locator("#rail .dropdown-menu.show").get_by_role("link", name="Delete the drive").click()
    page.locator("#confirmModal").wait_for(state="visible", timeout=5000)
    page.locator("#confirmModal").get_by_role("button", name="Delete", exact=True).click()
    page.locator("#drivesPane").wait_for(state="visible", timeout=8000)
    check("Delete the drive removes it", drive_of(page) is None)
    check("and the page is back at every drive", crumbs(page) == ["Drives"])


def run_phone(page):
    page.goto(BASE + "/")
    page.locator("#rail").wait_for(timeout=8000)
    page.keyboard.press("Escape")  # the drawer opens by itself with no volume open
    page.locator("#drivesPane").wait_for(state="visible", timeout=8000)
    check(
        "phone: the drives pane does not scroll sideways",
        page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"),
    )
    shot(page, "drives-phone.png")


with sync_playwright() as pw:
    browser = pw.chromium.launch(**({"executable_path": CHROMIUM} if CHROMIUM else {}))
    for label, context, fn in (
        ("desktop", {"viewport": {"width": 1280, "height": 800}}, run_desktop),
        ("phone", {"viewport": {"width": 390, "height": 844}, "is_mobile": True, "has_touch": True}, run_phone),
    ):
        print(f"-- {label}")
        ctx = browser.new_context(device_scale_factor=2 if SHOTS else 1, **context)
        page = ctx.new_page()
        watch(page)
        try:
            fn(page)
        except Exception as e:  # a timeout is a failed check, and the rest still runs
            print("EXCEPTION:", str(e).split("\n")[0])
            failures.append(f"{label}: exception")
        ctx.close()
    browser.close()

check("no page errors: %r" % page_errors, not page_errors)
print("FAILED:" if failures else "ALL PASS", failures)
sys.exit(1 if failures else 0)

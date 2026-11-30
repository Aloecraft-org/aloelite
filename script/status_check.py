"""Real-browser verification of the status bar at the foot of the rail.

It starts its own drive manager, because it stops it and starts it again:

    python script/status_check.py       # CHROMIUM=/path/to/chrome to override

ALOELITE_WEB names another server program to start instead of the Python
one (CI sets it to the Rust aloelite-web), as conformance/manager does.
ALOELITE_STATUS_SWITCH is the flag the restart turns on (default --webdav);
empty restarts with no switch and leaves out the check that reads it back,
for a server that does not serve WebDAV.
ALOELITE_STATUS_MOUNT_FLAG is the flag the bar names for turning mounts on
(default --fuse; the Rust server does not take --fuse yet and names
--mount-dir).

It checks the line that is always there, the rows a click opens and that the
browser remembers them open, what the bar says while the drive manager does
not answer, and that a page older than the drive manager serving it says
"Restarted" and offers a reload. On a phone it checks the bar inside the
rail's drawer.
Exit status is 0 only if every check passes.
"""

import os
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.request

from playwright.sync_api import sync_playwright

PORT = int(os.environ.get("ALOELITE_STATUS_PORT", "8439"))
BASE = f"http://127.0.0.1:{PORT}"
CHROMIUM = os.environ.get("CHROMIUM")
SHOTS = os.environ.get("ALOELITE_SHOTS")  # a directory: also save screenshots
SERVER = shlex.split(os.environ.get("ALOELITE_WEB", "")) or [sys.executable, "-m", "manager.web"]
SWITCH = os.environ.get("ALOELITE_STATUS_SWITCH", "--webdav")
MOUNT_FLAG = os.environ.get("ALOELITE_STATUS_MOUNT_FLAG", "--fuse")
ROWS = ["Version", "Mounts", "WebDAV", "S3", "Sign-in", "Address", "Data folder"]
failures = []
page_errors = []


def check(name, cond):
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        failures.append(name)


def shot(page, name):
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, name))


def settles(page, cond, timeout=5000):
    """Wait for what a click changes, then say whether it came."""
    try:
        page.wait_for_function(cond, timeout=timeout)
        return True
    except Exception:
        return False


class Manager:
    """A drive manager on PORT over one data root, started and stopped."""

    def __init__(self, root):
        self.root, self.proc = root, None

    def start(self, *flags):
        env = {k: v for k, v in os.environ.items() if not k.startswith("ALOELITE_")}
        self.proc = subprocess.Popen(
            [*SERVER, "--root", self.root]
            + ["-p", str(PORT), *flags],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(80):
            try:
                urllib.request.urlopen(BASE + "/health", timeout=1).close()
                return
            except OSError:
                time.sleep(0.25)
        raise SystemExit("the drive manager did not start")

    def stop(self):
        if self.proc is not None:
            self.proc.terminate()
            self.proc.wait(15)
            self.proc = None


def ask_now(page):
    """The bar asks every 15 seconds; ask now instead of waiting."""
    page.evaluate("Alpine.$data(document.querySelector('[x-data]')).loadStatus()")


def line(page):
    return " ".join(page.locator("#statusToggle").inner_text().split())


def rows(page):
    """The open rows as {label: text of its value and notes}."""
    return page.evaluate(
        """() => Object.fromEntries([...document.querySelectorAll('#statusRows .rs-row')]
            .map(r => [r.querySelector('dt').textContent.trim(),
                       r.querySelector('dd').innerText.replace(/\\s+/g, ' ').trim()]))"""
    )


def run(page, manager):
    page.goto(BASE)
    page.wait_for_selector("#railStatus .rs-dot.ok", timeout=8000)
    text = line(page)
    check(f"the line says it runs, its version and mounts ({text!r})", (
        text.startswith("Running ") and "Mounts off" in text
    ))
    check("the rows are closed at first", not page.locator("#statusRows").is_visible())
    shot(page, "status-closed.png")

    page.locator("#statusToggle").click()
    check("a click opens the rows", settles(
        page, "document.querySelectorAll('#statusRows .rs-row').length > 0"
    ))
    got = rows(page)
    check(f"the rows are {ROWS} ({list(got)})", list(got) == ROWS)
    check("mounts are off, with why", got.get("Mounts", "").startswith("Off ")
          and MOUNT_FLAG in got.get("Mounts", ""))
    check("the switches of the host are off", all(
        got.get(k) == "Off" for k in ("WebDAV", "S3", "Sign-in")
    ))
    check("the address is this computer's own", got.get("Address") == (
        f"127.0.0.1:{PORT} This computer only"
    ))
    check("the data folder is where the drives are", got.get("Data folder") == (
        os.path.abspath(manager.root)
    ))
    check("the toggle says it is open", (
        page.locator("#statusToggle").get_attribute("aria-expanded") == "true"
    ))
    shot(page, "status-open.png")

    page.reload()
    page.wait_for_selector("#railStatus .rs-dot.ok", timeout=8000)
    check("the browser remembers the rows open", settles(
        page, "document.querySelectorAll('#statusRows .rs-row').length > 0"
    ) and page.locator("#statusRows").is_visible())

    # -- the drive manager stops answering ----------------------------------
    manager.stop()
    ask_now(page)
    check("a drive manager that does not answer is not reachable", settles(
        page, "document.querySelector('#statusToggle').innerText.includes('Not reachable')"
    ))
    check("the dot is the one for down", page.locator("#railStatus .rs-dot.down").count() == 1)
    check("no reload is offered for that", not page.locator("#statusReload").is_visible())
    shot(page, "status-down.png")

    # -- and is started again, with another switch on --------------------------
    manager.start(*([SWITCH] if SWITCH else []))
    ask_now(page)
    check("a page older than the drive manager says it restarted", settles(
        page, "document.querySelector('#statusToggle').innerText.includes('Restarted')"
    ))
    # the button is shown on a later tick than the text: wait for it too
    check("it offers a reload", settles(
        page, "document.querySelector('#statusReload').offsetParent !== null"
    ))
    shot(page, "status-restarted.png")
    page.locator("#statusReload").click()
    page.wait_for_selector("#railStatus .rs-dot.ok", timeout=8000)
    check("after the reload it runs", line(page).startswith("Running "))
    check("no reload is offered any more", not page.locator("#statusReload").is_visible())
    settles(page, "document.querySelectorAll('#statusRows .rs-row').length > 0")
    if SWITCH == "--webdav":
        check("WebDAV, now on, says so and where", rows(page).get("WebDAV") == "On /dav")


def run_phone(page):
    page.goto(BASE)
    page.wait_for_selector("#railStatus .rs-dot.ok", state="attached", timeout=8000)
    if not page.locator("#rail").is_visible():
        page.get_by_role("button", name="Drives and volumes").first.click()
    check("phone: the bar is in the drawer", settles(
        page,
        """(() => { const b = document.querySelector('#statusToggle').getBoundingClientRect();
            return b.width > 0 && b.left >= 0 && b.bottom <= window.innerHeight + 1; })()""",
    ))
    check("phone: no sideways scroll", page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth"
    ))
    shot(page, "status-phone.png")


def main():
    with tempfile.TemporaryDirectory() as root, sync_playwright() as pw:
        manager = Manager(os.path.join(root, "data"))
        manager.start()
        launch = {"executable_path": CHROMIUM} if CHROMIUM else {}
        browser = pw.chromium.launch(**launch)
        try:
            page = browser.new_context(viewport={"width": 1200, "height": 760}).new_page()
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            run(page, manager)
            phone = browser.new_context(viewport={"width": 390, "height": 760}).new_page()
            phone.on("pageerror", lambda e: page_errors.append(str(e)))
            run_phone(phone)
        finally:
            browser.close()
            manager.stop()
    check(f"no script errors on the page ({page_errors})", not page_errors)
    print()
    print("FAILED: " + ", ".join(failures) if failures else "all checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

"""Real-browser verification of the manager UI's session handling.

Flask test clients are not browsers: per-client sessions once passed every
API test while being unusable in a real browser (the cookie was not reliably
stored/sent). This drives the actual admin UI in Chromium and is the only
check that covers that gap. It also caught two bootstrap modal races that
the API tests called green. Run it after any change to admin.html or to the
manager's auth paths; CI runs it as well, in main.yml's `manager-browser`
job, which stands a manager up with an encrypted volume and then runs this
file.

    pip install playwright              # browsers: see PLAYWRIGHT_BROWSERS_PATH
    ALOELITE_ROOT=/tmp/checkroot ALOELITE_API_PORT=8437 \
        ALOELITE_AUTH=cookie aloelite-web &
    curl -s -X POST http://127.0.0.1:8437/volumes \
        -H 'Content-Type: application/json' \
        -d '{"name":"vault","encrypted":true,"pin":"s3cret"}'
    python script/browser_check.py      # CHROMIUM=/path/to/chrome to override

Exit status is 0 only if every check passes.

Scenario (requires ALOELITE_AUTH=cookie):
  A1. Browser A: unlock encrypted volume via the PIN prompt -> file explorer
      works; badge is green 'attached' (NOT 'in use').
  A2. Leave the volume, open it again -> NO PIN prompt (session held).
  A3. Create a file through the editor and save -> appears in the listing.
  A4. "Mount the drive" and "FUSE mount…" are in the menus only where the
      host can make a FUSE mount (GET /policy's host_mount); CI's host cannot.
  B1. Browser B (separate profile): badge shows 'in use'; opening
      it -> PIN prompt directly.
  B2. After PIN: the listing is NOT empty (shows A's file).
  B3. B creates its own file -> save succeeds (no 'attach required').
  B4. B previews an audio file -> it plays from the download route by byte
      range and seeks; with the session cookie gone it falls back to a blob.
"""

import os
import sys

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

BASE = os.environ.get("ALOELITE_BASE", "http://127.0.0.1:8437")
PIN = os.environ.get("ALOELITE_PIN", "s3cret")
CHROMIUM = os.environ.get("CHROMIUM")  # None => playwright's own download
# How long a save or a listing may take before its check fails. The helpers
# below wait for what the page does and never for a length of time: an editor
# closed while its save is still on the way has unsaved edits, so the page
# asks "Discard changes?" and the editor stays open.
OUTCOME_MS = 8000
POLL_MS = 50  # how often a helper looks again while it waits
failures = []


def check(name, cond):
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        failures.append(name)


def open_vault(page):
    page.locator(".rail-vol", has_text="vault").first.locator(".rail-vol-open").click()


def unlock(page):
    pane = page.locator("#attachPane")
    pane.wait_for(state="visible", timeout=5000)
    pane.locator("input").first.fill(PIN)
    pane.get_by_role("button", name="Attach").click()


def wav_bytes(seconds):
    """A quiet mono tone, long enough that a seek has somewhere to go."""
    import io
    import math
    import struct
    import wave

    rate = 8000
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(
            struct.pack("<h", int(3000 * math.sin(2 * math.pi * 440 * i / rate)))
            for i in range(rate * seconds)))
    return buf.getvalue()


def explorer_visible(page):
    page.locator("#explorer").wait_for(state="visible", timeout=5000)


def close_explorer(page):
    """The explorer is the page, so leaving it is leaving the volume's URL."""
    page.goto(f"{BASE}/")
    page.wait_for_selector("text=vault", timeout=8000)
    page.locator("#explorer").wait_for(state="hidden", timeout=5000)


def listed_files(page, want):
    """The explorer's file names, read once `want` is among them. Without it
    after OUTCOME_MS they are read as they stand, and the caller's check
    fails on what is missing."""
    rows = "#explorer tbody tr .exp-name"
    try:
        page.locator(f"{rows}:visible", has_text=want).first.wait_for(timeout=OUTCOME_MS)
    except PlaywrightTimeoutError:
        pass
    return [t for t in page.locator(rows).all_inner_texts() if t.strip()]


def new_file(page, name, text):
    page.get_by_role("button", name="+ New").click()
    page.get_by_role("link", name="New text file").click()
    ask = page.locator("#askModal")
    ask.wait_for(state="visible", timeout=5000)
    ask.locator("input").fill(name)
    ask.get_by_role("button", name="Create").click()
    ask.wait_for(state="hidden", timeout=5000)
    ed = page.locator("#edModal")
    ed.wait_for(state="visible", timeout=5000)
    ed.locator("textarea").fill(text)
    # The title's "unsaved" is the page's own word for edits the volume does
    # not hold, and what it asks about when the editor is closed. It has to be
    # there before the save, or its going away would say nothing.
    unsaved = ed.get_by_text("unsaved")
    unsaved.wait_for(state="visible", timeout=5000)
    ed.get_by_role("button", name="Save").click()
    # The save has landed when "unsaved" goes, and failed when the editor
    # says why. The Save button is no sign of either: it is off, and still
    # reads "Save", for a moment at the start of every save.
    err = ed.locator(".alert-danger:visible")
    waited = 0
    while unsaved.is_visible() and not err.count() and waited < OUTCOME_MS:
        page.wait_for_timeout(POLL_MS)
        waited += POLL_MS
    if err.count():
        save_err = err.inner_text()
    elif unsaved.is_visible():
        save_err = f"the save neither landed nor failed in {OUTCOME_MS} ms"
    else:
        save_err = ""
    ed.locator(".btn-close").click()
    if save_err:
        print("     the editor:", save_err)
        # the edits are unsaved, so the page asks before it closes the editor
        page.locator("#confirmModal").get_by_role("button", name="Discard").click()
    ed.wait_for(state="hidden", timeout=5000)
    return save_err


with sync_playwright() as pw:
    browser = pw.chromium.launch(**({"executable_path": CHROMIUM} if CHROMIUM else {}))
    # ---- browser A --------------------------------------------------------
    A = browser.new_context()
    a = A.new_page()
    a.goto(f"{BASE}/")
    a.wait_for_selector("text=vault", timeout=8000)

    open_vault(a)
    unlock(a)  # not mounted yet: unlock path
    explorer_visible(a)
    check("A1: explorer opens after unlock", True)

    close_explorer(a)
    a.reload()
    a.wait_for_selector("text=vault", timeout=8000)
    badge = a.locator(".rail-vol", has_text="vault").locator(".badge").first
    check("A1: badge is green 'attached' for the attaching browser",
          badge.inner_text().strip() == "attached")

    open_vault(a)
    pin_visible = False
    try:
        a.locator("#attachPane").wait_for(state="visible", timeout=1500)
        pin_visible = True
    except Exception:
        pass
    check("A2: reopen does NOT ask for the PIN again", not pin_visible)
    explorer_visible(a)

    err = new_file(a, "from-a.txt", "written by browser A")
    check("A3: editor save in A succeeds", err == "")
    close_explorer(a)

    can_mount = a.evaluate(
        "fetch('/policy').then(r => r.json()).then(p => p.host_mount.allowed)")
    try:  # the page has the same answer once the entry's state says so
        a.wait_for_function(
            "(can) => [...document.querySelectorAll('.rail-fs .dropdown-item')]"
            ".some(x => x.textContent === 'Mount the drive'"
            " && (x.parentElement.style.display !== 'none') === can)",
            arg=can_mount, timeout=OUTCOME_MS)
    except PlaywrightTimeoutError:
        pass
    a.locator(".rail-fs .rail-menu").first.click()
    a.locator(".rail-fs .dropdown-menu.show").wait_for(state="visible", timeout=5000)
    check("A4: 'Mount the drive' is offered only where the host can mount",
          a.get_by_role("link", name="Mount the drive").is_visible() == can_mount)
    a.keyboard.press("Escape")
    a.get_by_role("button", name="More actions for vault").click()
    a.locator(".rail-vol .dropdown-menu.show").wait_for(state="visible", timeout=5000)
    check("A4: 'FUSE mount…' is offered only where the host can mount",
          a.get_by_role("link", name="FUSE mount…").is_visible() == can_mount)
    a.keyboard.press("Escape")

    # ---- browser B (fresh profile: no cookies, no localStorage) -----------
    B = browser.new_context()
    b = B.new_page()
    b.goto(f"{BASE}/")
    b.wait_for_selector("text=vault", timeout=8000)
    badge_b = b.locator(".rail-vol", has_text="vault").locator(".badge:visible").first
    check("B1: other browser sees grey 'in use'",
          badge_b.inner_text().strip().startswith("in use"))

    open_vault(b)
    unlock(b)  # attach path: PIN prompt directly
    explorer_visible(b)
    names = listed_files(b, "from-a.txt")
    check("B2: listing after attach is NOT empty (sees A's file)",
          any("from-a.txt" in n for n in names))

    err = new_file(b, "from-b.txt", "written by browser B")
    check("B3: editor save in B succeeds (no 'attach required')", err == "")
    names = listed_files(b, "from-b.txt")
    check("B3: B's file appears in the listing",
          any("from-b.txt" in n for n in names))

    # ---- B4: media plays from the download route, by byte range -----------
    # An encrypted volume is the hard case: a media element cannot send the
    # session header, so it has to get in on the session cookie.
    seen = []
    b.on("response", lambda r: seen.append((r.status, r.headers.get("content-range")))
         if "tone.wav" in r.url and "/download" in r.url else None)
    b.locator("#rail input[type=file][multiple]").set_input_files([
        {"name": name, "mimeType": "audio/wav", "buffer": wav_bytes(seconds=20)}
        for name in ("tone.wav", "tone-2.wav")])
    b.locator("#explorer tbody tr", has_text="tone-2.wav").wait_for(timeout=8000)
    b.locator("#explorer tbody tr a:visible", has_text="tone.wav").click()
    audio = b.locator("#pvModal audio")
    audio.wait_for(state="visible", timeout=5000)
    b.wait_for_function(
        "document.querySelector('#pvModal audio').readyState >= 1", timeout=8000)
    src = audio.evaluate("a => a.currentSrc")
    check("B4: audio plays from the route, not from a blob held in memory",
          "/files/download" in src and not src.startswith("blob:"))
    check("B4: the route answered with a byte range (206)",
          any(st == 206 and cr for st, cr in seen))
    audio.evaluate("a => { a.currentTime = 15; }")
    b.wait_for_function(
        "document.querySelector('#pvModal audio').readyState >= 2"
        " && document.querySelector('#pvModal audio').currentTime >= 14", timeout=8000)
    check("B4: seeking lands where it was asked to",
          abs(audio.evaluate("a => a.duration") - 20) < 0.5)
    b.locator("#pvModal .btn-close").click()
    b.locator("#pvModal").wait_for(state="hidden", timeout=5000)

    # The cookie is gone but this browser still holds the token (a restarted
    # browser): streaming is refused, and the preview loads the file whole.
    # A second file, because the browser keeps what it already played.
    B.clear_cookies()
    b.locator("#explorer tbody tr a:visible", has_text="tone-2.wav").click()
    audio.wait_for(state="visible", timeout=5000)
    b.wait_for_function(
        "document.querySelector('#pvModal audio').currentSrc.startsWith('blob:')"
        " && document.querySelector('#pvModal audio').readyState >= 1", timeout=8000)
    check("B4: without the cookie the preview falls back to a blob and still plays",
          abs(audio.evaluate("a => a.duration") - 20) < 0.5)

    browser.close()

print("ALL PASS" if not failures else f"FAILURES: {failures}")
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

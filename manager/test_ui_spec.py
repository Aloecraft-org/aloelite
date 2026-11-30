"""
manager/ui-spec.yaml is held to the page it describes, the way
test_api_spec.py holds api-spec.yaml to the routes.

The spec is only useful while it is true. These tests fail when the template
or the script stops matching it: a region whose id is gone, a utility bar
mode in one place and not the other, a badge the page no longer shows, or a
retired word in front of a person.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest
import yaml

from manager.api import create_app
from manager.engine.store import JsonVolumeStore
from manager.events import KINDS as _EVENT_KINDS

_HERE = Path(__file__).resolve().parent
_SPEC = yaml.safe_load((_HERE / "ui-spec.yaml").read_text())
_TEMPLATE = (_HERE / _SPEC["meta"]["files"]["template"]).read_text()
_SCRIPT = (_HERE / _SPEC["meta"]["files"]["script"]).read_text()

# Attributes whose value a person reads (or hears), and the Alpine bindings
# that compute one. A bound value is an expression, so only its string
# literals count.
_SHOWN_ATTRS = {"title", "placeholder", "aria-label", "alt"}
_BOUND_ATTRS = {"x-text", "x-html"} | {":" + a for a in _SHOWN_ATTRS}
_LITERAL = re.compile(r"'((?:[^'\\]|\\.)*)'|`((?:[^`\\]|\\.)*)`")


class _Shown(HTMLParser):
    """Collects what the template puts in front of a person."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        for name, value in attrs:
            if not value:
                continue
            if name in _SHOWN_ATTRS:
                self.out.append(value)
            elif name in _BOUND_ATTRS:
                self.out += [a or b for a, b in _LITERAL.findall(value)]

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.out.append(data)


def _shown_by_template() -> list[str]:
    parser = _Shown()
    parser.feed(_TEMPLATE)
    return parser.out


def _sentences_in_script() -> list[str]:
    """String literals a person may be shown: the ones with a space in them.
    A literal without one is an id, a key or a route, not a sentence. Read a
    line at a time with comments dropped, so an apostrophe in a comment
    cannot pair with a quote on another line."""
    out = []
    for line in _SCRIPT.splitlines():
        code = re.sub(r"(^|\s)//.*$", "", line)
        for a, b in _LITERAL.findall(code):
            text = a or b
            if " " in text and not text.startswith("/"):
                out.append(text)
    return out


def _dialog(dialog_id: str) -> str:
    """The markup of one dialog: from its opening tag to the next dialog's."""
    start = _TEMPLATE.index(f'<div class="modal fade" id="{dialog_id}"')
    end = _TEMPLATE.find('<div class="modal fade"', start + 1)
    return _TEMPLATE[start : end if end != -1 else len(_TEMPLATE)]


def _event_phrases() -> list[str]:
    """The Events page prints these as the server sends them."""
    return [text for kind in _EVENT_KINDS.values() for text in (kind.label, kind.text)]


def test_every_region_is_in_the_template():
    for region in _SPEC["regions"]:
        assert f'id="{region["id"]}"' in _TEMPLATE, (
            f"ui-spec.yaml names region {region['name']!r} with id "
            f"{region['id']!r}, which admin.html does not have"
        )


def test_utility_bar_modes_match_the_script():
    block = re.search(r"utilModes:\s*\{(.*?)\n    \},", _SCRIPT, re.S)
    assert block, "admin.js no longer declares utilModes"
    in_script = set(re.findall(r"^\s*(\w+):\s*\{", block.group(1), re.M))
    in_spec = set(_SPEC["utility_bar"]["modes"])
    assert in_script == in_spec
    for mode, entry in _SPEC["utility_bar"]["modes"].items():
        assert f'id="{entry["input"]}"' in _TEMPLATE, f"{mode}: no such input"
        assert f"setUtil('{mode}')" in _TEMPLATE, f"{mode}: not in the mode menu"


def test_every_page_address_is_routed_by_the_script():
    """A `#/<page>` address in the spec is one _applyHash knows."""
    route = re.search(r"match\(/\^#\\/\(([a-z|]+)\)\$/\)", _SCRIPT)
    assert route, "admin.js no longer routes page addresses in _applyHash"
    routed = set(route.group(1).split("|"))
    in_spec = {u[2:] for u in _SPEC["urls"] if re.fullmatch(r"#/[a-z]+", u)}
    assert routed == in_spec


def test_the_events_page_has_its_filters_and_pager():
    for name in _SPEC["events"]["filters"]:
        assert f'id="{name}"' in _TEMPLATE, f"no filter with id {name!r}"
    for button in ("evNewer", "evOlder"):
        assert f'id="{button}"' in _TEMPLATE, f"no pager button with id {button!r}"


def test_the_page_asks_for_every_policy_answer_the_spec_says_it_hides():
    """Both directions: what the spec says is hidden is asked for in the
    template, and what GET /policy answers about a person is in the spec."""
    from manager.api import _POLICY_WHO

    hides = set(_SPEC["host_policy"]["hides"])
    assert hides == {name.split(".", 1)[1] for name in _POLICY_WHO}
    for key in hides | set(_SPEC["host_policy"]["cannot"]):
        assert f"can('{key}')" in _TEMPLATE, f"admin.html never asks can('{key}')"
    assert "'/policy'" in _SCRIPT
    for limit in _SPEC["host_policy"]["limits"]:
        assert f"policy?.{limit}" in _SCRIPT, f"admin.js never reads {limit}"
    assert f'id="{_SPEC["host_policy"]["says_why"]["id"]}"' in _TEMPLATE


def test_every_badge_is_on_the_page():
    shown = " ".join(_shown_by_template())
    for state, entry in _SPEC["volume_states"].items():
        if entry["badge"]:
            assert entry["badge"] in shown, f"{state}: badge text not on the page"
    # the same badge for a volume another program holds, with its own tooltip
    other = _SPEC["volume_states"]["in_use"]["other_program"]["tooltip"]
    shown_when = re.escape('x-show="!v.mounted && v.other_mounts > 0"')
    badge = re.search(rf"<span {shown_when}[^>]*>", _TEMPLATE)
    assert badge and f'title="{other}"' in badge.group(0)


def test_a_drive_is_mounted_and_unmounted_from_its_menu():
    """drive_mount: both actions are in the template, each bound to the call
    that does it, and the rail says where a mounted drive is."""
    actions = _SPEC["drive_mount"]["actions"]
    for call, label in (
        ("mountAsk(f)", actions["mount"]),
        ("unmountFs(f)", actions["unmount"]),
    ):
        item = re.search(rf'@click\.prevent="{re.escape(call)}">([^<]*)</a>', _TEMPLATE)
        assert item and item.group(1) == label, f"{label!r} is not in a drive's menu"
    # "Mount the drive" asks in its dialog first, whose button mounts
    dialog = _SPEC["drive_mount"]["dialog"]
    body = _dialog(dialog["id"])
    assert f">{dialog['name']} <" in body
    button = re.search(r'@click="dmMount\(\)"[^>]*>\s*<span x-text="([^"]*)"', body)
    assert button and f"'{dialog['button']}'" in button.group(1)
    assert "this.mountFs(this.dmTarget)" in _SCRIPT
    for call, route in (("mountFs", "'POST'"), ("unmountFs", "'DELETE'")):
        body = re.search(rf"async {call}\(f\) \{{(.*?)\n    \}},", _SCRIPT, re.S)
        assert body, f"admin.js has no {call}"
        assert f"{route}, `/filesystems/${{f.id}}/mount`" in body.group(1)
    assert "f.mount.host_path" in _TEMPLATE, "the rail does not say where"
    # a volume of a mounted drive takes no mount name of its own
    assert 'x-show="!driveMount(mountTarget)"' in _TEMPLATE


def test_what_the_host_said_about_mounting_is_in_the_mount_dialogs_only():
    """drive_mount.notes: each note the spec words is worded so in the
    script, both Mount dialogs list the notes, and nothing outside a dialog
    does."""
    table = re.search(r"_MOUNT_NOTES: \{(.*?)\n    \},", _SCRIPT, re.S)
    assert table, "admin.js no longer declares _MOUNT_NOTES"
    for name, (label, value) in _SPEC["drive_mount"]["notes"].items():
        assert f"'{name}': {{ label: '{label}', value: '{value}' }}" in table.group(1)
    lists = 'x-for="n in mountNotes"'
    for dialog in (_SPEC["drive_mount"]["dialog"]["id"], "mountModal"):
        assert lists in _dialog(dialog), f"{dialog} does not show the notes"
    assert _TEMPLATE.count(lists) == 2
    assert "preflightWarnings" not in _TEMPLATE, "a warning is on the page itself"
    # the status bar words them under Mounts, and its line takes no colour
    # from them
    rows = re.search(r"get statusRows\(\) \{(.*?)\n    \},", _SCRIPT, re.S)
    assert rows and "this.mountNotes.map" in rows.group(1)
    line = re.search(r"get statusLine\(\) \{(.*?)\n    \},", _SCRIPT, re.S)
    assert line and "mountNotes" not in line.group(1)
    assert "preflightWarnings" not in line.group(1)


def test_the_status_bar_has_the_line_and_the_rows_the_spec_names():
    """status: each state of the line and each row is in the script under
    the spec's words, and the bar asks the route the spec names."""
    spec = _SPEC["status"]
    line = re.search(r"get statusLine\(\) \{(.*?)\n    \},", _SCRIPT, re.S)
    assert line, "admin.js no longer has statusLine"
    assert re.findall(r"state: '([^']+)'", line.group(1)) == [
        "Not reachable",
        "Connecting",
        "Restarted",
        "Running",
    ]
    assert set(spec["line"]) == set(re.findall(r"state: '([^']+)'", line.group(1)))
    rows = re.search(r"get statusRows\(\) \{(.*?)\n    \},", _SCRIPT, re.S)
    assert rows, "admin.js no longer has statusRows"
    labels = re.findall(r"(?:label: |sw\()'([^']+)'", rows.group(1))
    assert labels == spec["rows"]
    assert "'GET', '/health/status'" in _SCRIPT
    assert "aloe_status" in _SCRIPT, "the open rows are not remembered"
    bar = re.search(
        r'<div class="rail-status" id="railStatus">(.*?)</aside>', _TEMPLATE, re.S
    )
    assert bar, "the status bar is not the last thing in the rail"
    assert 'x-for="row in statusRows"' in bar.group(1)
    assert '@click="location.reload()"' in bar.group(1)
    assert 'x-show="statusRestarted"' in bar.group(1)


def test_a_new_drive_is_made_with_a_table_of_its_volumes():
    """drives.create and the New drive dialog: the table starts with the
    volume the spec names, its Encrypted column is a padlock with that
    tooltip, and "Create drive" needs a volume."""
    body = _dialog("driveModal")
    header = re.search(r'<th scope="col" class="vt-enc"[^>]*>', body)
    assert header and 'title="Encrypted"' in header.group(0)
    assert 'data-bs-toggle="tooltip"' in header.group(0)
    create = re.search(
        r'<button[^>]*id="ndCreate"[^>]*>\s*<span x-text="([^"]*)"', body
    )
    assert create and "'Create drive'" in create.group(1)
    assert "!ndVols.length" in create.group(0), (
        "Create drive is offered without a volume"
    )
    assert "_FIRST_VOLUME: 'main'" in _SCRIPT
    assert "'POST', '/filesystems'" in _SCRIPT
    assert 'id="ndChunk"' in body and "</span> Advanced</button>" in body
    # the New volume dialog adds to a drive and never makes one
    assert "'Drive is required.'" in _SCRIPT


def test_a_drive_is_deleted_from_its_menu_and_a_volume_alone_never_takes_it():
    item = re.search(r'@click\.prevent="deleteFs\(f\)">([^<]*)</a>', _TEMPLATE)
    assert item and item.group(1) == "Delete drive"
    assert "'DELETE', `/filesystems/${f.id}`" in _SCRIPT
    assert "Its drive stays." in _dialog("delModal")


def test_the_page_is_in_one_place_and_the_address_says_which():
    """location and urls: the three places are the script's scopes, and a
    drive's address is written and read back."""
    places = [k for k in _SPEC["location"] if k != "rules"]
    scope = re.search(r"get scope\(\) \{(.*?)\n    \},", _SCRIPT, re.S)
    assert scope, "admin.js no longer has scope"
    assert sorted(re.findall(r"'(\w+)'", scope.group(1))) == sorted(places)
    assert "#/d/<drive id>" in _SPEC["urls"]
    assert "'#/d/' + this.curDrive.id" in _SCRIPT
    assert "match(/^#\\/d\\/([^/]+)$/)" in _SCRIPT


def test_pinned_and_recent_are_the_two_lists_the_spec_names():
    groups = re.search(r"_SHORTCUT_GROUPS: \[(.*?)\n    \],", _SCRIPT, re.S)
    assert groups, "admin.js no longer declares _SHORTCUT_GROUPS"
    assert (
        re.findall(r"label: '(\w+)'", groups.group(1)) == _SPEC["shortcuts"]["groups"]
    )
    assert "'GET', '/shortcuts'" in _SCRIPT
    assert "aloe_rail" in _SCRIPT, "the folded headings are not remembered"


def test_a_placeholder_is_a_label_and_never_an_example():
    """rules.no_example_values: no field for a name has a placeholder, no
    placeholder reads as an example, and all are drawn lighter than a value."""
    fields = re.findall(r"<(?:input|textarea)\b[^>]*>", _TEMPLATE, re.S)
    for tag in fields:
        shown = re.search(r'\splaceholder="([^"]*)"', tag)
        if shown:
            assert not re.search(r"\bmy-|e\.g\.|example", shown.group(1)), tag
    for name in ("ndName", "newName", "mountPath", "dmName"):
        tag = next((t for t in fields if f'x-model="{name}"' in t), None)
        assert tag and "placeholder" not in tag, f"{name}: {tag}"
    assert "::placeholder { color: var(--bs-tertiary-color); }" in _TEMPLATE


def test_the_info_card_shows_s3_and_sets_nothing():
    """s3: the Info card's section has the rows the spec lists and nothing to
    set, the page words every reason the server gives for a volume that is
    not served, and it asks GET /s3 for all of it."""
    from manager.s3 import NOT_SERVED

    vol = _SPEC["s3"]["volume"]
    section = re.search(
        rf'<div x-show="infoS3" id="{vol["id"]}">(.*?)\n            </div>',
        _TEMPLATE,
        re.S,
    )
    assert section, "the Info card has no S3 section"
    card = section.group(1)
    assert f'<h6 class="info-head">{vol["heading"]}</h6>' in card
    assert re.findall(r"<dt>([^<]*)</dt>", card) == vol["rows"]
    assert re.findall(r"<button[^>]*>([^<]*)</button>", card) == [vol["copy"]]
    assert not re.search(r"<(select|input|form)\b", card), "the section sets something"
    assert f"'{vol['no_write']}'" in card

    table = re.search(r"_S3_NOT_SERVED: \{(.*?)\n    \},", _SCRIPT, re.S)
    assert table, "admin.js no longer declares _S3_NOT_SERVED"
    reasons = vol["status"]["reasons"]
    assert re.findall(r"^\s*(\w+):", table.group(1), re.M) == list(NOT_SERVED)
    assert list(reasons) == list(NOT_SERVED)
    for words in reasons.values():
        assert words in table.group(1), words
    status = vol["status"]
    assert f"'{status['served']}'" in _SCRIPT
    assert status["not_served"].split("<")[0] in _SCRIPT
    for words in vol["addressing"]:
        assert words.split("(")[0] in _SCRIPT, words
    assert "'GET', '/s3'" in _SCRIPT


def test_webdav_is_set_from_a_drive_s_menu_and_a_volume_s_info_card():
    """webdav: a drive's two actions are in its menu, each bound to the call
    that sets it; the Info card has the section with its options, the
    address and its Copy button; and none of it shows unless the host serves
    WebDAV."""
    dav = _SPEC["webdav"]
    for call, label in (
        ("setDriveDav(f, true)", dav["drive"]["actions"]["on"]),
        ("setDriveDav(f, false)", dav["drive"]["actions"]["off"]),
    ):
        item = re.search(rf'@click\.prevent="{re.escape(call)}">([^<]*)</a>', _TEMPLATE)
        assert item and item.group(1) == label, f"{label!r} is not in a drive's menu"
    assert "'PUT', `/filesystems/${f.id}/webdav`" in _SCRIPT
    assert "'PUT', `/volumes/${this.infoVol.id}/webdav`" in _SCRIPT

    volume = dav["volume"]
    section = re.search(
        rf'<div x-show="infoDav" id="{volume["id"]}">(.*?)\n            </div>',
        _TEMPLATE,
        re.S,
    )
    assert section, "the Info card has no WebDAV section"
    card = section.group(1)
    assert f'<h6 class="info-head">{volume["heading"]}</h6>' in card
    same, on, off = volume["options"]
    assert f">{on}</option>" in card and f">{off}</option>" in card
    assert f"`{same} (" in _SCRIPT, "the unset option does not say what the drive gives"
    labels = (volume["status"], volume["address"])
    for label in (*labels, volume["password"][0], volume["sign_in"][0]):
        assert f">{label}</dt>" in card, label
    for value in (volume["paused"], volume["password"][1], volume["sign_in"][1]):
        assert f">{value}</" in card, value
    # which of the two a volume has: the PIN if it is encrypted, else a
    # user while sign-in is on
    assert "this.infoDav?.on && this.infoVol?.encrypted" in _SCRIPT
    assert "!this.infoVol.encrypted && this.usersOn" in _SCRIPT
    assert f">{volume['copy']}</button>" in card
    # offered only where the host serves it: a drive or a volume then has
    # `webdav`, and the card's section hangs on the volume's
    assert """x-show="f.webdav && can('webdav') && !f.webdav.on""" in _TEMPLATE
    assert """x-show="f.webdav && can('webdav') && f.webdav.on""" in _TEMPLATE


def test_the_page_calls_itself_what_the_spec_says():
    """rules.naming: the product's name beside the logo (the rail's brand, and
    the header's while signed out), as the header's label and on the sign-in
    pane, and the program's name in none of them."""
    shown_as, program = _SPEC["meta"]["shown_as"], _SPEC["meta"]["name"]
    beside_logo = re.findall(
        r"<img [^>]*favicon\.svg[^>]*>\s*<span[^>]*>([^<]*)</span>", _TEMPLATE
    )
    assert beside_logo == [shown_as, shown_as], beside_logo
    header = re.search(r'<nav class="app-header[^>]*aria-label="([^"]*)"', _TEMPLATE)
    assert header and header.group(1) == shown_as, "the header's label"
    heading = re.search(r'id="signInPane".*?<h6[^>]*>([^<]*)</h6>', _TEMPLATE, re.S)
    assert heading, "the sign-in pane has no heading"
    assert shown_as in heading.group(1) and program not in heading.group(1)


@pytest.mark.parametrize("word", _SPEC["vocabulary"]["retired"])
def test_no_retired_word_is_shown(word):
    pattern = re.compile(rf"\b{re.escape(word)}", re.I)
    for where, texts in (
        ("admin.html", _shown_by_template()),
        ("admin.js", _sentences_in_script()),
        ("events.py", _event_phrases()),
    ):
        hits = [t.strip()[:80] for t in texts if pattern.search(t)]
        assert not hits, f"{where} shows the retired word {word!r}: {hits}"


def test_the_page_is_served_where_the_spec_says(tmp_path):
    store = JsonVolumeStore(str(tmp_path / "store.json"))
    try:
        app = create_app(store, supervisor=None, aloelite_root=str(tmp_path))
        r = app.test_client().get(_SPEC["meta"]["served_at"])
        assert r.status_code == 200
        assert f"<title>{_SPEC['meta']['title']}</title>" in r.data.decode()
    finally:
        store.close()

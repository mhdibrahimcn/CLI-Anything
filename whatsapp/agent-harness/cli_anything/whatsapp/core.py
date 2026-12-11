"""Send WhatsApp messages through the WhatsApp Mac app.

Contacts are looked up in the app's local database (read-only). Sending opens
``whatsapp://send?phone=...&text=...`` and presses Return in WhatsApp, then
checks the app's message database to confirm the message was recorded.
"""

import os
import re
import sqlite3
import subprocess
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

BUNDLE_ID = "net.whatsapp.WhatsApp"
DATA_DIR = Path.home() / "Library" / "Group Containers" / "group.net.whatsapp.WhatsApp.shared"
APPLE_EPOCH = 978307200  # 2001-01-01, Core Data timestamps


class WhatsAppError(Exception):
    pass


@dataclass
class Contact:
    name: str
    phone: str  # digits only, with country code

    def to_dict(self):
        return {"name": self.name, "phone": self.phone}


def data_dir():
    return Path(os.environ.get("WA_DATA_DIR", DATA_DIR))


def _connect(name):
    path = data_dir() / name
    if not path.exists():
        raise WhatsAppError(f"{path} not found. Is WhatsApp for Mac installed and signed in?")
    return sqlite3.connect(f"file:{urllib.parse.quote(str(path))}?mode=ro", uri=True)


def _digits(value):
    return re.sub(r"\D", "", value or "")


def _query(name, sql):
    try:
        conn = _connect(name)
    except WhatsAppError:
        return []
    try:
        return conn.execute(sql).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def load_contacts():
    """Address-book contacts, plus 1:1 chats with people who aren't in the address book.

    Most chats are keyed by a privacy ID (``...@lid``) rather than a phone
    number. The number comes from the address book or, failing that, from
    WhatsApp's LID.sqlite account table.
    """
    book = _query(
        "ContactsV2.sqlite",
        "SELECT ZFULLNAME, ZGIVENNAME, ZBUSINESSNAME, ZWHATSAPPID, ZLID FROM ZWAADDRESSBOOKCONTACT "
        "WHERE ZWHATSAPPID LIKE '%@s.whatsapp.net'",
    )
    contacts = {}
    lid_phone = {}
    for full, given, business, jid, lid in book:
        name = full or given or business
        phone = _digits(jid.split("@")[0])
        if lid and phone:
            lid_phone[lid] = phone
        if name and phone:
            contacts[phone] = Contact(name=name.strip(), phone=phone)

    for lid, number in _query("LID.sqlite", "SELECT ZIDENTIFIER, ZPHONENUMBER FROM ZWAZACCOUNT WHERE ZPHONENUMBER IS NOT NULL"):
        lid_phone.setdefault(lid, _digits(number))

    chats = _query(
        "ChatStorage.sqlite",
        "SELECT ZCONTACTJID, ZPARTNERNAME FROM ZWACHATSESSION "
        "WHERE ZSESSIONTYPE = 0 AND ZREMOVED = 0 AND ZPARTNERNAME IS NOT NULL",
    )
    for jid, name in chats:
        if jid.endswith("@s.whatsapp.net"):
            phone = _digits(jid.split("@")[0])
        else:
            phone = lid_phone.get(jid)
        if phone and name.strip() and phone not in contacts:
            contacts[phone] = Contact(name=name.strip(), phone=phone)

    if not contacts and not book and not chats:
        raise WhatsAppError(f"No WhatsApp data found in {data_dir()}. Is WhatsApp for Mac installed and signed in?")
    return sorted(contacts.values(), key=lambda c: c.name.lower())


def find_contacts(query):
    q = query.strip().lower()
    contacts = load_contacts()
    for test in (
        lambda n: n == q,
        lambda n: n.startswith(q),
        lambda n: any(w.startswith(q) for w in n.split()),
        lambda n: q in n,
    ):
        hits = [c for c in contacts if test(c.name.lower())]
        if hits:
            return hits
    return []


def resolve(target):
    """Return the Contact a name or phone number refers to."""
    digits = _digits(target)
    if digits and len(digits) >= 8 and not re.search(r"[A-Za-z]", target):
        match = next((c for c in load_contacts() if c.phone == digits), None)
        return match or Contact(name=f"+{digits}", phone=digits)
    hits = find_contacts(target)
    if not hits:
        raise WhatsAppError(f'No WhatsApp contact matches "{target}". Use a phone number with country code.')
    if len(hits) > 1:
        listing = "\n".join(f"  {c.name}  +{c.phone}" for c in hits[:15])
        raise WhatsAppError(f'"{target}" matches {len(hits)} contacts. Be more specific:\n{listing}')
    return hits[0]


def send_url(phone, text):
    return f"whatsapp://send?phone={phone}&text={urllib.parse.quote(text, safe='')}"


def _osascript(script):
    return subprocess.run(["osascript", "-e", script], capture_output=True, text=True)


def _ax_trusted():
    """Ask macOS whether this process (via its parent app) may post keystrokes."""
    import ctypes

    services = ctypes.cdll.LoadLibrary(
        "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
    )
    services.AXIsProcessTrusted.restype = ctypes.c_bool
    return bool(services.AXIsProcessTrusted())


def check_accessibility():
    # Not an osascript probe: "UI elements enabled" reads false even when
    # keystrokes are allowed, and an empty keystroke passes even when they
    # are not.
    if not _ax_trusted():
        raise WhatsAppError(
            "This app needs Accessibility permission to press Return in WhatsApp.\n"
            "System Settings > Privacy & Security > Accessibility: turn on the app you run this from "
            "(Terminal, iTerm, T3 Code, Claude...), then restart that app."
        )


def _whatsapp_frontmost():
    result = _osascript(
        f'tell application "System Events" to get frontmost of '
        f'(first process whose bundle identifier is "{BUNDLE_ID}")'
    )
    return result.stdout.strip() == "true"


def _press_return():
    result = _osascript(
        f'tell application "System Events" to tell '
        f'(first process whose bundle identifier is "{BUNDLE_ID}") to keystroke return'
    )
    if result.returncode != 0:
        raise WhatsAppError(f"Could not press Return in WhatsApp: {result.stderr.strip()}")


def _frontmost_app():
    result = _osascript(
        'tell application "System Events" to get bundle identifier of '
        "(first process whose frontmost is true)"
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def _restore_focus(previous):
    """Hide WhatsApp and bring back the app that was in front before sending."""
    if not previous or previous == BUNDLE_ID:
        return
    _osascript(
        f'tell application "System Events" to set visible of '
        f'(first process whose bundle identifier is "{BUNDLE_ID}") to false'
    )
    _osascript(f'tell application id "{previous}" to activate')


def _find_sent(text, since):
    """Return the chat JID of an outgoing message with this text recorded after `since`."""
    try:
        conn = _connect("ChatStorage.sqlite")
    except WhatsAppError:
        return None
    try:
        row = conn.execute(
            "SELECT s.ZCONTACTJID FROM ZWAMESSAGE m JOIN ZWACHATSESSION s ON s.Z_PK = m.ZCHATSESSION "
            "WHERE m.ZISFROMME = 1 AND m.ZTEXT = ? AND m.ZMESSAGEDATE >= ? "
            "ORDER BY m.ZMESSAGEDATE DESC LIMIT 1",
            (text, since - APPLE_EPOCH - 2),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return row[0] if row else None


def send(
    target, text, *, dry_run=False, load_delay=1.5, confirm_timeout=15.0, restore_focus=True
):
    if not text.strip():
        raise WhatsAppError("Message is empty.")
    contact = resolve(target)
    result = {"to": contact.name, "phone": contact.phone}
    if dry_run:
        return {**result, "status": "dry-run"}

    check_accessibility()
    previous = _frontmost_app() if restore_focus else ""
    started = time.time()
    opened = subprocess.run(["open", send_url(contact.phone, text)], capture_output=True, text=True)
    if opened.returncode != 0:
        raise WhatsAppError(f"Could not open WhatsApp: {opened.stderr.strip()}")

    try:
        deadline = time.time() + 10
        while not _whatsapp_frontmost():
            if time.time() > deadline:
                raise WhatsAppError("WhatsApp did not come to the front. Nothing was sent.")
            time.sleep(0.2)
        time.sleep(load_delay)
        _press_return()
        # Let WhatsApp take the keypress before it loses focus.
        time.sleep(0.3)
    finally:
        _restore_focus(previous)

    deadline = time.time() + confirm_timeout
    while time.time() < deadline:
        chat = _find_sent(text, started)
        if chat:
            return {**result, "status": "sent", "chat": chat}
        time.sleep(0.5)
    return {
        **result,
        "status": "unconfirmed",
        "note": "Return was pressed but the message did not show up in WhatsApp's database. Check the app.",
    }


# Files --------------------------------------------------------------------------
#
# WhatsApp for Mac takes a file pasted into a chat: images and videos open its
# media preview (where a caption can be typed), anything else goes as a document.
# There is no menu item or shortcut for "send as document", and the attach button
# is not reachable from scripts, so a photo or video cannot be forced to go as a
# document yet.

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".heic", ".heif", ".webp"}
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".3gp"}
MAX_FILE_BYTES = 2 * 1024**3  # WhatsApp's limit for any file
KIND_BY_MESSAGE_TYPE = {1: "image", 2: "video", 8: "document"}

_COPY_FILE_JS = """ObjC.import("AppKit");
function run(argv) {
  var board = $.NSPasteboard.generalPasteboard;
  board.clearContents;
  return board.writeObjects($([$.NSURL.fileURLWithPath(argv[0])])) ? "ok" : "failed";
}"""


def file_kind(path):
    suffix = Path(path).suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        return "image"
    if suffix in VIDEO_SUFFIXES:
        return "video"
    return "document"


def _check_file(path, as_document):
    path = Path(path).expanduser()
    if not path.is_file():
        raise WhatsAppError(f"No file at {path}.")
    path = path.resolve()
    size = path.stat().st_size
    if size == 0:
        raise WhatsAppError(f"{path.name} is empty.")
    if size > MAX_FILE_BYTES:
        raise WhatsAppError(f"{path.name} is {size / 1024**3:.1f} GB; WhatsApp's limit is 2 GB.")
    if not os.access(path, os.R_OK):
        raise WhatsAppError(f"Can't read {path}.")
    kind = file_kind(path)
    if as_document and kind != "document":
        raise WhatsAppError(
            f"Sending a {kind} as a document isn't supported yet: WhatsApp for Mac has no "
            f"menu item or shortcut for it. Send it as a {kind}, or zip it first."
        )
    return path, size, kind


def _jxa(script, *args):
    return subprocess.run(
        ["osascript", "-l", "JavaScript", "-e", script, *args], capture_output=True, text=True
    )


def _clipboard_text():
    result = subprocess.run(["pbpaste"], capture_output=True, text=True)
    return result.stdout if result.returncode == 0 else None


def _set_clipboard_text(text):
    subprocess.run(["pbcopy"], input=text, capture_output=True, text=True)


def _paste():
    result = _osascript(
        f'tell application "System Events" to tell '
        f'(first process whose bundle identifier is "{BUNDLE_ID}") to keystroke "v" using command down'
    )
    if result.returncode != 0:
        raise WhatsAppError(f"Could not paste into WhatsApp: {result.stderr.strip()}")


def _find_sent_file(since):
    """Return (chat JID, kind) of an outgoing image, video or document recorded after `since`."""
    try:
        conn = _connect("ChatStorage.sqlite")
    except WhatsAppError:
        return None
    try:
        row = conn.execute(
            "SELECT s.ZCONTACTJID, m.ZMESSAGETYPE FROM ZWAMESSAGE m "
            "JOIN ZWACHATSESSION s ON s.Z_PK = m.ZCHATSESSION "
            "WHERE m.ZISFROMME = 1 AND m.ZMESSAGETYPE IN (1, 2, 8) AND m.ZMESSAGEDATE >= ? "
            "ORDER BY m.ZMESSAGEDATE DESC LIMIT 1",
            (since - APPLE_EPOCH - 2,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return (row[0], KIND_BY_MESSAGE_TYPE[row[1]]) if row else None


def send_file(
    target,
    path,
    *,
    caption="",
    as_document=False,
    dry_run=False,
    load_delay=1.5,
    attach_delay=2.5,
    confirm_timeout=30.0,
    restore_focus=True,
):
    """Send an image, video or document to a contact through the WhatsApp Mac app.

    The file is pasted into the chat; a caption, if any, goes into WhatsApp's
    preview before Return. Text on the clipboard is put back afterwards.
    """
    path, size, kind = _check_file(path, as_document)
    contact = resolve(target)
    result = {
        "to": contact.name,
        "phone": contact.phone,
        "file": str(path),
        "kind": kind,
        "size": size,
    }
    if caption:
        result["caption"] = caption
    if dry_run:
        return {**result, "status": "dry-run"}

    check_accessibility()
    previous = _frontmost_app() if restore_focus else ""
    saved_clipboard = _clipboard_text()
    started = time.time()
    opened = subprocess.run(
        ["open", f"whatsapp://send?phone={contact.phone}"], capture_output=True, text=True
    )
    if opened.returncode != 0:
        raise WhatsAppError(f"Could not open WhatsApp: {opened.stderr.strip()}")

    try:
        deadline = time.time() + 10
        while not _whatsapp_frontmost():
            if time.time() > deadline:
                raise WhatsAppError("WhatsApp did not come to the front. Nothing was sent.")
            time.sleep(0.2)
        time.sleep(load_delay)
        copied = _jxa(_COPY_FILE_JS, str(path))
        if copied.stdout.strip() != "ok":
            raise WhatsAppError(f"Could not put {path.name} on the clipboard. Nothing was sent.")
        _paste()
        time.sleep(attach_delay)
        if caption:
            _set_clipboard_text(caption)
            _paste()
            time.sleep(0.3)
        _press_return()
        time.sleep(0.3)
    finally:
        _restore_focus(previous)
        if saved_clipboard:
            _set_clipboard_text(saved_clipboard)

    deadline = time.time() + confirm_timeout
    while time.time() < deadline:
        found = _find_sent_file(started)
        if found:
            chat, sent_kind = found
            return {**result, "status": "sent", "chat": chat, "sent_as": sent_kind}
        time.sleep(0.5)
    return {
        **result,
        "status": "unconfirmed",
        "note": "Return was pressed but no file showed up in WhatsApp's database. Check the app.",
    }

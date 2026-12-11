import json
import sqlite3
import subprocess
import time

import pytest
from click.testing import CliRunner

from cli_anything.whatsapp import core
from cli_anything.whatsapp.whatsapp_cli import cli

CONTACTS = [
    ("Asha Rao", "Asha", None, "919800000001@s.whatsapp.net", "111@lid"),
    ("Asha Menon", "Asha", None, "919800000002@s.whatsapp.net", None),
    ("Bilal Khan", "Bilal", None, "447700900003@s.whatsapp.net", None),
    (None, None, "Corner Bakery", "14155550004@s.whatsapp.net", None),
    ("Group-ish", None, None, "1203630000@g.us", None),
]

# (Z_PK, jid, session type, removed, partner name)
CHATS = [
    (1, "447700900003@s.whatsapp.net", 0, 0, "Bilal K"),
    (2, "111@lid", 0, 0, "Asha (work)"),
    (3, "222@lid", 0, 0, "Dev Patel"),
    (4, "333@lid", 0, 0, "No Number"),
    (5, "1203630000@g.us", 1, 0, "Family"),
    (6, "444@lid", 0, 1, "Deleted Chat"),
    (7, "491700000005@s.whatsapp.net", 0, 0, "Erik"),
]

# LID.sqlite account rows: (lid, phone)
ACCOUNTS = [("222@lid", "+44 7700 900006"), ("444@lid", "4915100000007")]


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setenv("WA_DATA_DIR", str(tmp_path))
    c = sqlite3.connect(tmp_path / "ContactsV2.sqlite")
    c.execute("CREATE TABLE ZWAADDRESSBOOKCONTACT (ZFULLNAME, ZGIVENNAME, ZBUSINESSNAME, ZWHATSAPPID, ZLID)")
    c.executemany("INSERT INTO ZWAADDRESSBOOKCONTACT VALUES (?,?,?,?,?)", CONTACTS)
    c.commit()
    c.close()
    c = sqlite3.connect(tmp_path / "LID.sqlite")
    c.execute("CREATE TABLE ZWAZACCOUNT (ZIDENTIFIER, ZPHONENUMBER)")
    c.executemany("INSERT INTO ZWAZACCOUNT VALUES (?,?)", ACCOUNTS)
    c.commit()
    c.close()
    c = sqlite3.connect(tmp_path / "ChatStorage.sqlite")
    c.execute("CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID, ZSESSIONTYPE, ZREMOVED, ZPARTNERNAME)")
    c.execute("CREATE TABLE ZWAMESSAGE (ZCHATSESSION, ZISFROMME, ZTEXT, ZMESSAGEDATE, ZMESSAGETYPE DEFAULT 0)")
    c.executemany("INSERT INTO ZWACHATSESSION VALUES (?,?,?,?,?)", CHATS)
    c.commit()
    c.close()
    return tmp_path


def record_sent(path, text, chat=1, when=None, message_type=0):
    c = sqlite3.connect(path / "ChatStorage.sqlite")
    c.execute(
        "INSERT INTO ZWAMESSAGE (ZCHATSESSION, ZISFROMME, ZTEXT, ZMESSAGEDATE, ZMESSAGETYPE) "
        "VALUES (?, 1, ?, ?, ?)",
        (chat, text, (when or time.time()) - core.APPLE_EPOCH, message_type),
    )
    c.commit()
    c.close()


class FakeMac:
    """Stands in for `open`, `osascript` and the clipboard. Records what would have happened."""

    def __init__(self, data_path, accessibility=True, deliver=True):
        self.data_path = data_path
        self.accessibility = accessibility
        self.deliver = deliver
        self.opened = []
        self.returns = 0
        self.text = None
        self.scripts = []
        self.clipboard = "user's clipboard"
        self.pasted = []
        self.file_type = None  # WhatsApp message type to record for a file send

    def __call__(self, args, **kwargs):
        if args[0] == "open":
            self.opened.append(args[1])
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[0] == "pbpaste":
            return subprocess.CompletedProcess(args, 0, self.clipboard, "")
        if args[0] == "pbcopy":
            self.clipboard = kwargs["input"]
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[1] == "-l":
            self.clipboard = ("file", args[5])
            return subprocess.CompletedProcess(args, 0, "ok\n", "")
        script = args[2]
        self.scripts.append(script)
        if 'keystroke "v" using command down' in script:
            self.pasted.append(self.clipboard)
            return subprocess.CompletedProcess(args, 0, "", "")
        if "whose frontmost is true" in script:
            return subprocess.CompletedProcess(args, 0, "com.example.editor\n", "")
        if "set visible" in script or script.endswith("to activate"):
            return subprocess.CompletedProcess(args, 0, "", "")
        if "frontmost" in script:
            return subprocess.CompletedProcess(args, 0, "true\n", "")
        if "keystroke return" in script:
            self.returns += 1
            if self.deliver and self.file_type:
                record_sent(self.data_path, None, message_type=self.file_type)
            elif self.deliver:
                record_sent(self.data_path, self.text)
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(script)


@pytest.fixture(autouse=True)
def granted(monkeypatch):
    """Never ask the real macOS; tests that need a refusal override this."""
    monkeypatch.setattr(core, "_ax_trusted", lambda: True)


@pytest.fixture
def mac(data, monkeypatch):
    fake = FakeMac(data)
    monkeypatch.setattr(core.subprocess, "run", fake)
    return fake


def test_contacts_skip_groups_and_use_business_name(data):
    names = [c.name for c in core.load_contacts()]
    assert "Corner Bakery" in names
    assert "Group-ish" not in names


def test_chat_without_contact_uses_lid_account_number(data):
    assert core.resolve("Dev Patel").phone == "447700900006"


def test_chat_with_phone_jid_and_no_contact(data):
    assert core.resolve("erik").phone == "491700000005"


def test_contact_name_wins_over_chat_name(data):
    names = {c.phone: c.name for c in core.load_contacts()}
    assert names["447700900003"] == "Bilal Khan"
    assert names["919800000001"] == "Asha Rao"


def test_chats_without_number_groups_and_deleted_are_skipped(data):
    names = {c.name for c in core.load_contacts()}
    assert not names & {"No Number", "Family", "Deleted Chat"}


def test_works_without_lid_database(data):
    (data / "LID.sqlite").unlink()
    with pytest.raises(core.WhatsAppError, match="No WhatsApp contact"):
        core.resolve("Dev Patel")
    assert core.resolve("Bilal Khan").phone == "447700900003"


def test_resolve_by_unique_name(data):
    assert core.resolve("bilal").phone == "447700900003"


def test_resolve_ambiguous_name_lists_matches(data):
    with pytest.raises(core.WhatsAppError, match="matches 2 contacts"):
        core.resolve("asha")


def test_resolve_exact_name_beats_prefix(data):
    assert core.resolve("Asha Rao").phone == "919800000001"


def test_resolve_phone_formats(data):
    assert core.resolve("+44 7700 900003").name == "Bilal Khan"
    unknown = core.resolve("+1 (212) 555-0100")
    assert unknown.phone == "12125550100"
    assert unknown.name == "+12125550100"


def test_resolve_unknown_name(data):
    with pytest.raises(core.WhatsAppError, match="No WhatsApp contact"):
        core.resolve("nobody")


def test_send_url_encodes_text():
    url = core.send_url("447700900003", "hi & bye\nline 2 ✓")
    assert url.startswith("whatsapp://send?phone=447700900003&text=")
    assert "&text=hi%20%26%20bye%0Aline%202%20%E2%9C%93" in url


def test_send_confirms_via_database(mac):
    mac.text = "hello there"
    result = core.send("Bilal", "hello there", load_delay=0)
    assert result["status"] == "sent"
    assert result["chat"] == "447700900003@s.whatsapp.net"
    assert mac.returns == 1
    assert mac.opened == [core.send_url("447700900003", "hello there")]


def test_send_unconfirmed_when_nothing_recorded(data, monkeypatch):
    fake = FakeMac(data, deliver=False)
    monkeypatch.setattr(core.subprocess, "run", fake)
    result = core.send("Bilal", "hello", load_delay=0, confirm_timeout=0.3)
    assert result["status"] == "unconfirmed"


def test_old_identical_message_does_not_count_as_sent(data, monkeypatch):
    record_sent(data, "hello", when=time.time() - 3600)
    fake = FakeMac(data, deliver=False)
    monkeypatch.setattr(core.subprocess, "run", fake)
    assert core.send("Bilal", "hello", load_delay=0, confirm_timeout=0.3)["status"] == "unconfirmed"


def test_send_refuses_without_accessibility(data, monkeypatch):
    fake = FakeMac(data, accessibility=False)
    monkeypatch.setattr(core.subprocess, "run", fake)
    monkeypatch.setattr(core, "_ax_trusted", lambda: False)
    with pytest.raises(core.WhatsAppError, match="Accessibility"):
        core.send("Bilal", "hello", load_delay=0)
    assert fake.opened == [] and fake.returns == 0


def test_ambiguous_target_sends_nothing(mac):
    with pytest.raises(core.WhatsAppError):
        core.send("asha", "hello", load_delay=0)
    assert mac.opened == [] and mac.returns == 0


def test_dry_run_sends_nothing(mac):
    assert core.send("Bilal", "hello", dry_run=True)["status"] == "dry-run"
    assert mac.opened == [] and mac.returns == 0


def test_cli_send_json(mac):
    mac.text = "on my way"
    result = CliRunner().invoke(cli, ["--json", "send", "Bilal", "on", "my", "way"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["status"] == "sent"


def test_cli_error_exit_code(data):
    result = CliRunner().invoke(cli, ["send", "asha", "hi"])
    assert result.exit_code == 1
    assert "matches 2 contacts" in result.output


def test_cli_find(data):
    result = CliRunner().invoke(cli, ["--json", "find", "asha"])
    assert [c["name"] for c in json.loads(result.output)] == ["Asha Menon", "Asha Rao"]


def test_send_hides_whatsapp_and_restores_previous_app(mac):
    core.send("Bilal", "hello", load_delay=0, confirm_timeout=1)
    after_return = mac.scripts[[i for i, x in enumerate(mac.scripts) if "keystroke return" in x][0] + 1 :]
    assert any("set visible" in x and "to false" in x for x in after_return)
    assert after_return[-1] == 'tell application id "com.example.editor" to activate'


# Files ----------------------------------------------------------------------


@pytest.fixture
def photo(tmp_path):
    path = tmp_path / "beach.jpg"
    path.write_bytes(b"\xff\xd8 not really a jpeg")
    return path


@pytest.mark.parametrize(
    "name, kind",
    [("a.JPG", "image"), ("b.heic", "image"), ("c.mp4", "video"), ("d.MOV", "video"),
     ("e.pdf", "document"), ("f.zip", "document"), ("g.mkv", "document"), ("noext", "document")],
)
def test_file_kind(name, kind):
    assert core.file_kind(name) == kind


def test_send_file_dry_run_touches_nothing(data, photo, monkeypatch):
    def no_mac(*args, **kwargs):
        raise AssertionError("dry run must not run anything")

    monkeypatch.setattr(core.subprocess, "run", no_mac)
    result = core.send_file("Bilal", photo, caption="sunset", dry_run=True)
    assert result == {
        "to": "Bilal Khan", "phone": "447700900003", "file": str(photo.resolve()),
        "kind": "image", "size": photo.stat().st_size, "caption": "sunset", "status": "dry-run",
    }


def test_send_file_rejects_missing_and_empty_files(data, tmp_path):
    with pytest.raises(core.WhatsAppError, match="No file"):
        core.send_file("Bilal", tmp_path / "nope.pdf", dry_run=True)
    (tmp_path / "empty.pdf").write_bytes(b"")
    with pytest.raises(core.WhatsAppError, match="empty"):
        core.send_file("Bilal", tmp_path / "empty.pdf", dry_run=True)
    with pytest.raises(core.WhatsAppError, match="No file"):
        core.send_file("Bilal", tmp_path, dry_run=True)


def test_send_file_rejects_files_over_2_gb(data, photo, monkeypatch):
    monkeypatch.setattr(core, "MAX_FILE_BYTES", 4)
    with pytest.raises(core.WhatsAppError, match="2 GB"):
        core.send_file("Bilal", photo, dry_run=True)


def test_media_as_document_is_refused_even_in_dry_run(data, tmp_path):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"x")
    with pytest.raises(core.WhatsAppError, match="as a document isn't supported"):
        core.send_file("Bilal", video, as_document=True, dry_run=True)
    pdf = tmp_path / "notes.pdf"
    pdf.write_bytes(b"x")
    assert core.send_file("Bilal", pdf, as_document=True, dry_run=True)["kind"] == "document"


def test_send_file_ambiguous_name_sends_nothing(data, photo, mac):
    with pytest.raises(core.WhatsAppError, match="matches 2"):
        core.send_file("Asha", photo, load_delay=0, attach_delay=0)
    assert mac.opened == [] and mac.returns == 0


def test_send_file_pastes_file_then_caption_and_restores(data, photo, mac):
    mac.file_type = 1
    result = core.send_file("Bilal", photo, caption="sunset", load_delay=0, attach_delay=0)
    assert mac.opened == ["whatsapp://send?phone=447700900003"]
    assert mac.pasted == [("file", str(photo.resolve())), "sunset"]
    assert mac.returns == 1
    assert mac.clipboard == "user's clipboard"
    assert mac.scripts[-1] == 'tell application id "com.example.editor" to activate'
    assert result["status"] == "sent" and result["sent_as"] == "image"


def test_send_file_without_caption_pastes_only_the_file(data, tmp_path, mac):
    pdf = tmp_path / "report.pdf"
    pdf.write_bytes(b"%PDF")
    mac.file_type = 8
    result = core.send_file("+44 7700 900003", pdf, load_delay=0, attach_delay=0)
    assert mac.pasted == [("file", str(pdf.resolve()))]
    assert result["sent_as"] == "document" and result["kind"] == "document"


def test_send_file_unconfirmed_when_nothing_recorded(data, photo, mac):
    mac.deliver = False
    result = core.send_file("Bilal", photo, load_delay=0, attach_delay=0, confirm_timeout=0.2)
    assert result["status"] == "unconfirmed"


def test_send_file_refuses_without_accessibility(data, photo, monkeypatch):
    fake = FakeMac(data)
    monkeypatch.setattr(core.subprocess, "run", fake)
    monkeypatch.setattr(core, "_ax_trusted", lambda: False)
    with pytest.raises(core.WhatsAppError, match="Accessibility"):
        core.send_file("Bilal", photo, load_delay=0, attach_delay=0)
    assert fake.opened == [] and fake.pasted == []


def test_cli_send_file_dry_run(data, photo):
    out = CliRunner().invoke(cli, ["--json", "send-file", "Bilal", str(photo), "--caption", "hi", "--dry-run"])
    assert out.exit_code == 0, out.output
    assert json.loads(out.output)["kind"] == "image"
    out = CliRunner().invoke(cli, ["send-file", "Bilal", str(photo), "--dry-run"])
    assert out.output.startswith("Would send image beach.jpg")

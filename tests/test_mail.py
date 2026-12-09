"""Offline mail tests. Mock transport and local fixtures only: no network, no real mailbox, no real password."""
import json
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate, parseaddr
from pathlib import Path

import httpx
import pytest

from portal_mcp import cli, notices, tools
from portal_mcp.mail import eas, tools as mail
from portal_mcp.mail.eas import FILTER_90D, FILTER_ALL, WINDOW_90D, WINDOW_ALL, Eas, MailError
from portal_mcp.mail.wbxml import E, decode, encode
from portal_mcp.server import build

PW = "secret-pw"
USER = "me@bnbu.edu.cn"


@pytest.fixture(autouse=True)
def _reset_mail_client():
    mail.reset_client()
    yield
    mail.reset_client()


def test_wbxml_roundtrip():
    n = E("AirSync:Sync", E("AirSync:Collections", E("AirSync:Collection", E("AirSync:SyncKey", value="0"),
          E("AirSyncBase:BodyPreference", E("AirSyncBase:Type", value="4")), E("ComposeMail:Mime", value=b"a\r\nb"))))
    d = decode(encode(n))
    assert d.find("Collections").find("Collection").text("SyncKey") == "0"
    assert d.find("Collections").find("Collection").find("BodyPreference").text("Type") == "4"
    assert d.find("Collections").find("Collection").find("Mime").value == b"a\r\nb"


def test_no_personal_account_or_wrong_host():
    root = Path(eas.__file__).resolve().parent
    blob = "\n".join(p.read_text(encoding="utf-8") for p in root.glob("*.py"))
    assert "shihj" not in blob and "exmail-mcp-state" not in blob and "/workspace" not in blob
    assert 'DEFAULT_HOST = "https://ex.exmail.qq.com"' in blob
    assert "https://ex.qq.com" not in blob
    assert eas.DEFAULT_HOST == "https://ex.exmail.qq.com"


def test_build_message_threading_and_attachment(tmp_path):
    f = tmp_path / "a.txt"
    f.write_bytes("你好".encode())
    m = mail.build_message(USER, ["A <a@bnbu.edu.cn>"], ["c@bnbu.edu.cn"], ["b@bnbu.edu.cn"], "Re: 你好", "正文",
                           [str(f)], "<orig@bnbu.edu.cn>", "<r0@bnbu.edu.cn>")
    assert m["In-Reply-To"] == "<orig@bnbu.edu.cn>" and m["References"] == "<r0@bnbu.edu.cn> <orig@bnbu.edu.cn>"
    back = mail.parse_mime(m.as_bytes())
    assert str(back["Subject"]) == "Re: 你好" and "正文" in mail.plain_body(back)
    assert [a["name"] for a in mail.attachments_of(back)] == ["a.txt"]
    assert b"Bcc:" in m.as_bytes()
    with pytest.raises(MailError):
        mail.build_message(USER, ["a@bnbu.edu.cn"], [], [], "bad\nsubject", "x")


def test_since_parsing_and_sender_filter():
    assert mail.parse_since("2026-12-01") == "2026-11-30T16:00:00"
    assert mail.parse_since(None) is None and mail.parse_since("  ") is None
    hour = datetime.fromisoformat(mail.parse_since("1h")).replace(tzinfo=timezone.utc)
    assert timedelta(minutes=50) < datetime.now(timezone.utc) - hour < timedelta(minutes=70)
    with pytest.raises(MailError):
        mail.parse_since("yesterdayish")
    assert mail.sender_matches("Teacher <Teacher@BNBU.edu.cn>", "@bnbu.edu.cn")
    assert not mail.sender_matches("Teacher <teacher@notbnbu.edu.cn>", "@bnbu.edu.cn")
    assert not mail.sender_matches("Teacher <teacher@sub.bnbu.edu.cn>", "@bnbu.edu.cn")
    assert mail.sender_matches("Prof Chen <c@gmail.com>", "chen")
    assert mail.sender_matches("anyone", "")
    assert mail.safe_filename("..") == "attachment" and mail.safe_filename("a/b.txt") == "a_b.txt"


class FakeServer:
    def __init__(self, mime: bytes = b""):
        self.reqs: list[httpx.Request] = []
        self.mime = mime
        self.folder_syncs = 0
        self.provision_keys: list[str | None] = []
        self.fail_wbxml_send = False
        self.transport = httpx.MockTransport(self.handler)

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.reqs.append(req)
        assert req.url.host == "exmail.test"
        cmd = req.url.params["Cmd"]
        if cmd == "Provision":
            root = decode(req.content)
            key = root.find("Policies").find("Policy").text("PolicyKey")
            self.provision_keys.append(key)
            return httpx.Response(200, content=encode(_provision(key and "perm" or "temp")))
        if cmd == "FolderSync":
            self.folder_syncs += 1
            if self.folder_syncs == 1 and self.provision_keys == [] and req.headers.get("X-MS-PolicyKey") == "0" and self._want_449:
                return httpx.Response(449)
            return httpx.Response(200, content=encode(_folders()))
        if cmd == "Sync":
            return httpx.Response(200, content=encode(self._sync(decode(req.content))))
        if cmd == "ItemOperations":
            return httpx.Response(200, content=encode(_fetch(self.mime)))
        if cmd == "SendMail":
            ctype = req.headers.get("content-type", "")
            if self.fail_wbxml_send and ctype.startswith("application/vnd.ms-sync"):
                return httpx.Response(400)
            return httpx.Response(200, content=b"")
        return httpx.Response(500)

    _want_449 = False

    def _sync(self, root):
        coll = root.find("Collections").find("Collection")
        key, fid = coll.text("SyncKey"), coll.text("CollectionId")
        opt = coll.find("Options")
        filt = opt.text("FilterType") if opt is not None else None
        if key == "0":
            body = [E("AirSync:SyncKey", value=f"k1-{fid}"), E("AirSync:CollectionId", value=fid),
                    E("AirSync:Status", value="1")]
        else:
            add = E("AirSync:Add", E("AirSync:ServerId", value=f"m-{fid}-{filt}"),
                    E("AirSync:ApplicationData",
                      E("Email:Subject", value=f"Sub {fid} {filt}"),
                      E("Email:From", value="Teacher <teacher@bnbu.edu.cn>"),
                      E("Email:To", value=USER),
                      E("Email:DateReceived", value="2026-12-01T01:00:00.000Z"),
                      E("Email:Read", value="0"),
                      E("AirSyncBase:Body", E("AirSyncBase:Type", value="1"),
                        E("AirSyncBase:Data", value="hello body"))))
            body = [E("AirSync:SyncKey", value=f"k2-{fid}-{filt}"), E("AirSync:CollectionId", value=fid),
                    E("AirSync:Status", value="1"), E("AirSync:Commands", add)]
        return E("AirSync:Sync", E("AirSync:Collections", E("AirSync:Collection", *body)))

    def filters(self):
        out = []
        for req in self.reqs:
            if req.url.params["Cmd"] != "Sync":
                continue
            coll = decode(req.content).find("Collections").find("Collection")
            opt = coll.find("Options")
            out.append((coll.text("CollectionId"), coll.text("SyncKey"), opt.text("FilterType") if opt is not None else None))
        return out

    def commands(self):
        return [r.url.params["Cmd"] for r in self.reqs]


def _folders():
    def add(sid, name, typ):
        return E("FolderHierarchy:Add", E("FolderHierarchy:ServerId", value=sid),
                 E("FolderHierarchy:ParentId", value="0"), E("FolderHierarchy:DisplayName", value=name),
                 E("FolderHierarchy:Type", value=str(typ)))
    return E("FolderHierarchy:FolderSync", E("FolderHierarchy:Status", value="1"),
             E("FolderHierarchy:SyncKey", value="fk1"),
             E("FolderHierarchy:Changes", add("2", "Inbox", 2), add("5", "Sent", 5), add("4", "Deleted", 4)))


def _provision(key):
    return E("Provision:Provision", E("Provision:Policies", E("Provision:Policy",
             E("Provision:PolicyKey", value=key), E("Provision:Status", value="1"))))


def _fetch(mime: bytes):
    return E("ItemOperations:ItemOperations", E("ItemOperations:Status", value="1"),
             E("ItemOperations:Response", E("ItemOperations:Fetch", E("ItemOperations:Status", value="1"),
               E("ItemOperations:Properties", E("AirSyncBase:Body", E("AirSyncBase:Type", value="4"),
                                               E("AirSyncBase:Data", value=mime))))))


def _client(tmp_path, fake: FakeServer, directory: Path | None = None) -> Eas:
    return Eas(USER, PW, host="https://exmail.test", directory=directory or tmp_path, transport=fake.transport)


def _password_not_leaked(fake: FakeServer):
    for req in fake.reqs:
        assert PW not in str(req.url)
        assert PW not in req.content.decode("latin1", "ignore")
        assert req.url.params["DeviceId"]
        assert "@" not in req.url.params["DeviceId"]


def test_device_id_is_random_and_stable(tmp_path):
    a = Eas(USER, PW, host="https://exmail.test", directory=tmp_path, transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    b = Eas(USER, PW, host="https://exmail.test", directory=tmp_path, transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    other = Eas(USER, PW, host="https://exmail.test", directory=tmp_path / "other",
                transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert a.device_id == b.device_id and a.device_id != other.device_id
    assert a.device_id.startswith("pm") and "@" not in a.device_id and USER not in a.device_id
    assert (tmp_path / "cache.sqlite3").is_file()


def test_cache_lives_under_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("ISPACE_CONFIG_DIR", str(tmp_path))
    c = Eas(USER, PW, host="https://exmail.test", transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    other = Eas("other@bnbu.edu.cn", PW, host="https://exmail.test",
                transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert c.dir.parent == tmp_path / "mail" and c.dir != other.dir
    assert USER not in str(c.dir)
    assert (c.dir / "cache.sqlite3").is_file()
    again = Eas(USER, PW, host="https://exmail.test", transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert again.dir == c.dir and again.device_id == c.device_id


def test_host_and_rejected_login(tmp_path, monkeypatch):
    monkeypatch.setenv("EXMAIL_HOST", "https://example.test")
    c = Eas(USER, PW, directory=tmp_path)
    assert c.host == "https://example.test"
    assert Eas(USER, PW, host="https://other.test/", directory=tmp_path / "b").host == "https://other.test"
    with pytest.raises(MailError):
        Eas(USER, PW, host="https://user:secret-pw@exmail.test", directory=tmp_path / "c")
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["auth"] = req.headers.get("authorization")
        return httpx.Response(401)
    bad = Eas(USER, PW, host="https://exmail.test", directory=tmp_path / "d", transport=httpx.MockTransport(handler))
    with pytest.raises(MailError) as e:
        bad.folders(refresh=True)
    assert "401" in str(e.value) and PW not in str(e.value) and "client-specific" in str(e.value)
    assert seen["auth"]  # basic auth is on the request, not in the error text


def test_provision_then_folder_sync(tmp_path):
    fake = FakeServer()
    fake._want_449 = True
    # The instance flag is read on the class in handler via self._want_449. Set it on the instance;
    # handler uses self._want_449, which finds the instance attribute.
    c = _client(tmp_path, fake)
    assert [f["name"] for f in c.folders(refresh=True)] == ["Inbox", "Deleted", "Sent"]
    assert [r.headers.get("X-MS-PolicyKey") for r in fake.reqs if r.url.params["Cmd"] == "FolderSync"] == ["0", "perm"]
    assert fake.provision_keys == [None, "temp"]
    assert c.policy_key == "perm"
    again = Eas(USER, PW, host="https://exmail.test", directory=tmp_path, transport=fake.transport)
    assert again.policy_key == "perm" and again.device_id == c.device_id


def test_default_sync_is_90_days_and_full_downloads_everything(tmp_path):
    fake = FakeServer()
    c = _client(tmp_path, fake)
    mail.set_client(c)
    first = c.sync_mailbox(full=False)
    filters = fake.filters()
    assert {f for _fid, key, f in filters if key != "0"} == {FILTER_90D}
    assert all(f is None for _fid, key, f in filters if key == "0")
    assert first["requested"] == WINDOW_90D and first["messages"] == 3  # inbox, sent, deleted
    _password_not_leaked(fake)
    listed = mail.mail_list(limit=10)
    assert listed["coverage"].startswith("about 90 days")
    assert {e["subject"] for e in listed["emails"]} == {f"Sub 2 {FILTER_90D}"}
    assert listed["emails"][0]["from"].startswith("Teacher")
    assert "2026-12-01" in listed["emails"][0]["date"] and listed["emails"][0]["unread"]
    found = mail.mail_search("hello")
    assert len(found["emails"]) == 2  # deleted folder is excluded from "all"
    full = mail.mail_sync(full=True)
    assert FILTER_ALL in {f for _fid, key, f in fake.filters() if key != "0"}
    assert full["coverage"] == "complete"
    assert mail.mail_search("hello")["coverage"] == "complete"
    assert {e["subject"] for e in mail.mail_list()["emails"]} == {f"Sub 2 {FILTER_ALL}"}
    _password_not_leaked(fake)


def test_send_preview_does_not_send_until_confirm(tmp_path):
    orig = EmailMessage()
    orig["From"] = "Teacher <teacher@bnbu.edu.cn>"
    orig["To"] = USER
    orig["Subject"] = "Homework"
    orig["Message-ID"] = "<orig@bnbu.edu.cn>"
    orig["References"] = "<root@bnbu.edu.cn>"
    orig["Date"] = formatdate(localtime=False)
    orig.set_content("Please read chapter 1.")
    fake = FakeServer(mime=orig.as_bytes())
    mail.set_client(_client(tmp_path, fake))
    preview = mail.mail_send(to="teacher@bnbu.edu.cn, assistant@bnbu.edu.cn", subject="Homework", body="Thanks",
                             cc="cc@bnbu.edu.cn", bcc="hidden@bnbu.edu.cn", reply_to_id="2:abc",
                             confirm=False)
    assert preview["sent"] is False and preview["confirm_required"] is True
    assert "approv" in preview["note"].lower()
    body = preview["preview"]
    assert body["to"] == ["teacher@bnbu.edu.cn", "assistant@bnbu.edu.cn"]
    assert body["cc"] == ["cc@bnbu.edu.cn"] and body["bcc"] == ["hidden@bnbu.edu.cn"]
    assert body["subject"] == "Re: Homework"
    assert "Thanks" in body["body"] and "Please read chapter 1." in body["body"]
    assert body["threading"]["in_reply_to"] == "<orig@bnbu.edu.cn>"
    assert body["threading"]["references"] == "<root@bnbu.edu.cn> <orig@bnbu.edu.cn>"
    assert body["from"] == USER and PW not in json.dumps(preview)
    assert "SendMail" not in fake.commands()
    # A string "false" must not send. The same arguments with confirm=true do.
    again = mail.mail_send(to=["teacher@bnbu.edu.cn"], subject="Re: Homework", body="Thanks", confirm="false")
    assert again["sent"] is False and "SendMail" not in fake.commands()
    with pytest.raises(MailError):
        mail.mail_send(to="not-an-email", subject="x", body="y", confirm=True)
    assert "SendMail" not in fake.commands()
    auto = mail.mail_send(subject="", body="OK", reply_to_id="2:abc")
    assert auto["sent"] is False
    assert auto["preview"]["to"] == ["Teacher <teacher@bnbu.edu.cn>"]
    assert auto["preview"]["subject"] == "Re: Homework"
    kept = mail.mail_send(subject="Re: Homework", body="OK", reply_to_id="2:abc")
    assert kept["preview"]["subject"] == "Re: Homework"
    assert "SendMail" not in fake.commands()
    note = tmp_path / "note.txt"
    note.write_text("hi")
    sent = mail.mail_send(to="teacher@bnbu.edu.cn", subject="Homework", body="Thanks", reply_to_id="2:abc",
                          attachments=[str(note)], confirm=True)
    assert sent["sent"] is True and sent["preview"]["attachments"] == [{"name": "note.txt", "bytes": 2}]
    send = [r for r in fake.reqs if r.url.params["Cmd"] == "SendMail"]
    assert len(send) == 1
    mime = decode(send[0].content).find("Mime").value
    assert b"Subject: Re: Homework" in mime and b"In-Reply-To: <orig@bnbu.edu.cn>" in mime
    assert b"Thanks" in mime and b"note.txt" in mime and PW.encode() not in mime
    assert decode(send[0].content).find("SaveInSentItems") is not None


def test_sendmail_falls_back_when_wbxml_is_rejected(tmp_path):
    fake = FakeServer()
    fake.fail_wbxml_send = True
    mail.set_client(_client(tmp_path, fake))
    mail.mail_send(to=["a@bnbu.edu.cn"], subject="s", body="b", confirm=True)
    sends = [r for r in fake.reqs if r.url.params["Cmd"] == "SendMail"]
    assert len(sends) == 2
    assert sends[1].headers["content-type"].startswith("message/rfc822")
    assert sends[1].url.params["SaveInSent"] == "T"
    assert b"Subject: s" in sends[1].content


def test_read_and_download_attachment(tmp_path):
    msg = EmailMessage()
    msg["From"] = "Teacher <teacher@bnbu.edu.cn>"
    msg["To"] = USER
    msg["Subject"] = "Files"
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = "<files@bnbu.edu.cn>"
    msg.set_content("see file")
    msg.add_attachment(b"hello-bytes", maintype="text", subtype="plain", filename="note.txt")
    tricky = EmailMessage()
    tricky["From"] = USER
    tricky["To"] = USER
    tricky["Subject"] = "x"
    tricky["Date"] = formatdate(localtime=False)
    tricky["Message-ID"] = "<t@bnbu.edu.cn>"
    tricky.add_attachment(b"hello", maintype="application", subtype="octet-stream", filename="..")
    tricky.add_attachment(b"reserved", maintype="application", subtype="octet-stream", filename="NUL")
    fake = FakeServer(mime=msg.as_bytes())
    mail.set_client(_client(tmp_path, fake))
    read = mail.mail_read("2:1")
    assert read["subject"] == "Files" and "see file" in read["body"]
    assert read["attachments"][0]["name"] == "note.txt"
    saved = mail.mail_download_attachment("2:1", "note", dest_dir=str(tmp_path / "out"))
    assert Path(saved["saved_to"]).read_bytes() == b"hello-bytes"
    assert Path(saved["saved_to"]).parent == (tmp_path / "out").resolve()
    fake.mime = tricky.as_bytes()
    escaped = mail.mail_download_attachment("2:1", "..", dest_dir=str(tmp_path / "out2"))
    assert Path(escaped["saved_to"]).parent == (tmp_path / "out2").resolve()
    assert Path(escaped["saved_to"]).name == "attachment"
    reserved = mail.mail_download_attachment("2:1", "NUL", dest_dir=str(tmp_path / "out2"))
    assert Path(reserved["saved_to"]).name == "_NUL"
    assert Path(reserved["saved_to"]).read_bytes() == b"reserved"
    with pytest.raises(MailError):
        mail.mail_download_attachment("2:1", "missing", dest_dir=str(tmp_path / "out"))


def _seed(tmp_path) -> Eas:
    c = Eas(USER, PW, host="https://exmail.test", directory=tmp_path,
            transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    now = datetime.now(timezone.utc)
    recent = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    old = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    c.db.execute(
        "INSERT INTO folders(id,parent,name,type,synckey,complete,synced_at,window) VALUES (?,?,?,?,?,?,?,?)",
        ("2", "0", "Inbox", 2, "k", 1, now.timestamp(), WINDOW_90D))

    def add(sid, subject, sender, date):
        c.db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     ("2", sid, subject, sender, USER, "", date, 0, 1, "[]", "body " + subject))

    add("a", "Recent school", "Teacher <teacher@bnbu.edu.cn>", recent)
    add("b", "Recent external", "Friend <friend@gmail.com>", recent)
    add("c", "Old school", "Teacher <teacher@bnbu.edu.cn>", old)
    c.db.commit()
    return c


def test_new_notices_include_recent_inbox_mail(site, tmp_path):
    tools.new_notices()  # iSpace baseline already exists; mail still has its own first window
    mail.set_client(_seed(tmp_path))
    res = tools.new_notices()
    titles = [n["title"] for n in res["notices"] if n["source"] == "mail"]
    assert set(titles) == {"Recent school", "Recent external"}
    assert "Old school" not in titles and "mail_error" not in res
    assert not res["first_run"] and res["sources"]["mail"]["first_run"]
    # Moving a previously observed old message inside the window must not alert.
    db = mail.client().db
    db.execute("UPDATE messages SET date_utc=(SELECT date_utc FROM messages WHERE sid='a') WHERE sid='c'")
    db.commit()
    assert tools.new_notices()["notices"] == []


def test_mail_from_filter_marks_others_seen(site, tmp_path):
    mail.set_client(_seed(tmp_path))
    res = tools.new_notices(mail_from="@bnbu.edu.cn")
    mail_titles = [n["title"] for n in res["notices"] if n["source"] == "mail"]
    assert mail_titles == ["Recent school"]
    assert [n for n in tools.new_notices()["notices"] if n["source"] == "mail"] == []


def test_watch_prints_matching_mail(site, tmp_path):
    mail.set_client(_seed(tmp_path))
    pushed, out = [], []
    lines = notices.watch(tools.client(), once=True, mail_from="@bnbu.edu.cn", out=out.append,
                          push=lambda t, b: pushed.append(b))
    assert any("Recent school" in ln and "teacher@bnbu.edu.cn" in ln for ln in lines)
    assert not any("Recent external" in ln for ln in lines)
    assert len(pushed) == 1


def test_mail_outage_does_not_hide_ispace_notices(site, monkeypatch):
    monkeypatch.setenv("EXMAIL_USER", USER)
    monkeypatch.setenv("EXMAIL_PASSWORD", PW)

    def boom(client):
        raise MailError("mailbox offline")

    monkeypatch.setattr(mail, "inbox_for_notices", boom)
    res = tools.new_notices(mark_seen=False)
    assert len(res["notices"]) == 3 and res["mail_error"] == "mailbox offline"
    pushed, out = [], []
    lines = notices.watch(tools.client(), once=True, out=out.append, push=lambda t, b: pushed.append(b))
    assert len(lines) == 3 and any(x.startswith("mail: mailbox offline") for x in out) and pushed


def test_cli_list_search_and_send_preview(site, capsys, tmp_path):
    seeded = _seed(tmp_path)
    mail.set_client(seeded)
    cli.main(["mail", "list", "--limit", "10"])
    listed = json.loads(capsys.readouterr().out)
    assert {e["subject"] for e in listed["emails"]} == {"Recent school", "Recent external", "Old school"}
    cli.main(["mail", "search", "external"])
    found = json.loads(capsys.readouterr().out)
    assert [e["subject"] for e in found["emails"]] == ["Recent external"]
    cli.main(["mail", "send", "--to", "teacher@bnbu.edu.cn", "--subject", "Hi", "--body", "Hello"])
    preview = json.loads(capsys.readouterr().out)
    assert preview["sent"] is False and preview["preview"]["body"] == "Hello"
    assert "preview_id" not in preview and "--confirm" in preview["note"] and "--preview-id" not in preview["note"]
    assert preview["preview"]["to"] == ["teacher@bnbu.edu.cn"] and PW not in json.dumps(preview)


def test_sync_mailbox_reports_partial_for_non_inbox_failure(tmp_path):
    class PartialServer(FakeServer):
        def handler(self, request):
            if request.url.params["Cmd"] == "Sync":
                coll = decode(request.content).find("Collections").find("Collection")
                if coll.text("CollectionId") == "5":
                    return httpx.Response(500)
            return super().handler(request)

    c = _client(tmp_path, PartialServer())
    mail.set_client(c)
    result = mail.mail_sync(full=True)
    assert result["coverage"].startswith("partial")
    folders = {row["name"]: row for row in result["folders"]}
    assert folders["Inbox"]["window"] == WINDOW_ALL and folders["Inbox"]["messages"] == 1
    assert "HTTP 500" in folders["Sent"]["error"]
    assert folders["Sent"]["window"] == "" and folders["Deleted"]["window"] == WINDOW_ALL


def test_mail_list_and_search_keep_sync_and_read_under_account_lock(tmp_path, monkeypatch):
    c = _client(tmp_path, FakeServer())
    mail.set_client(c)
    sync = c.sync_folder
    statements = []

    def checked_sync(fid):
        assert c._lock_depth == 1
        return sync(fid)

    def trace(statement):
        if statement.startswith(("SELECT * FROM messages", "SELECT window FROM folders")):
            statements.append((statement, c._lock_depth))

    monkeypatch.setattr(c, "sync_folder", checked_sync)
    c.db.set_trace_callback(trace)
    try:
        assert mail.mail_list()["emails"]
        assert mail.mail_search("hello")["emails"]
    finally:
        c.db.set_trace_callback(None)
    assert sum(statement.startswith("SELECT * FROM messages") for statement, _ in statements) == 2
    assert sum(statement.startswith("SELECT window FROM folders") for statement, _ in statements) == 3
    assert all(depth == 1 for _, depth in statements)


def test_credentials_env_and_mail_login_logout(monkeypatch, capsys):
    import keyring
    from keyring.backend import KeyringBackend

    class Mem(KeyringBackend):
        priority = 1
        store: dict = {}

        def get_password(self, s, k):
            return self.store.get((s, k))

        def set_password(self, s, k, v):
            self.store[(s, k)] = v

        def delete_password(self, s, k):
            self.store.pop((s, k), None)

    keyring.set_keyring(Mem())
    monkeypatch.delenv("EXMAIL_USER", raising=False)
    monkeypatch.delenv("EXMAIL_PASSWORD", raising=False)
    with pytest.raises(MailError):
        eas.get_credentials()
    monkeypatch.setattr("builtins.input", lambda *_: "not-an-address")
    monkeypatch.setattr("getpass.getpass", lambda *_: PW)
    with pytest.raises(SystemExit) as exc:
        cli.main(["mail", "login"])
    assert "full mail address" in str(exc.value)
    assert Mem.store == {}
    monkeypatch.setattr("builtins.input", lambda *_: USER)
    cli.main(["mail", "login"])
    assert Mem.store == {("portal-mcp-mail", "username"): USER, ("portal-mcp-mail", "password"): PW}
    assert PW not in capsys.readouterr().out and eas.get_credentials() == (USER, PW)
    assert ("ispace-mcp", "username") not in Mem.store
    monkeypatch.setenv("EXMAIL_USER", "env@bnbu.edu.cn")
    monkeypatch.setenv("EXMAIL_PASSWORD", "env-pw")
    assert eas.get_credentials() == ("env@bnbu.edu.cn", "env-pw")
    monkeypatch.delenv("EXMAIL_PASSWORD")
    with pytest.raises(MailError):
        eas.get_credentials()
    monkeypatch.delenv("EXMAIL_USER")
    cli.main(["mail", "logout"])
    assert Mem.store == {}


def test_switching_account_hides_the_previous_mailbox(tmp_path):
    transport = httpx.MockTransport(lambda r: httpx.Response(500))
    first = Eas("a@bnbu.edu.cn", PW, host="https://exmail.test", directory=tmp_path, transport=transport)
    first.db.execute(
        "INSERT INTO folders(id,parent,name,type,synckey,complete,synced_at,window) VALUES (?,?,?,?,?,?,?,?)",
        ("2", "0", "Inbox", 2, "k", 1, 1, "90d"))
    first.db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     ("2", "m", "Secret subject", "x@bnbu.edu.cn", "", "", "2026-12-01T00:00:00.000Z", 0, 1, "[]", "secret body"))
    first.db.execute("INSERT OR REPLACE INTO meta VALUES ('folder_key','9')")
    first.db.execute("INSERT OR REPLACE INTO meta VALUES ('policy_key','old-policy')")
    first.db.commit()
    second = Eas("b@bnbu.edu.cn", PW, host="https://exmail.test", directory=tmp_path, transport=transport)
    assert second.device_id == first.device_id
    assert second.policy_key == "0"
    assert second.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    assert second.db.execute("SELECT COUNT(*) FROM folders").fetchone()[0] == 0
    assert second.db.execute("SELECT v FROM meta WHERE k='folder_key'").fetchone() is None


def test_folder_resync_drops_folders_the_server_no_longer_has(tmp_path):
    def handler(req: httpx.Request) -> httpx.Response:
        key = decode(req.content).text("SyncKey")
        if key == "stale":
            body = E("FolderHierarchy:FolderSync", E("FolderHierarchy:Status", value="9"))
        else:
            body = E("FolderHierarchy:FolderSync", E("FolderHierarchy:Status", value="1"),
                     E("FolderHierarchy:SyncKey", value="fk2"),
                     E("FolderHierarchy:Changes",
                       E("FolderHierarchy:Add", E("FolderHierarchy:ServerId", value="2"),
                         E("FolderHierarchy:ParentId", value="0"),
                         E("FolderHierarchy:DisplayName", value="Inbox"),
                         E("FolderHierarchy:Type", value="2"))))
        return httpx.Response(200, content=encode(body))

    c = Eas(USER, PW, host="https://exmail.test", directory=tmp_path, transport=httpx.MockTransport(handler))
    c.db.execute("INSERT INTO folders(id,parent,name,type) VALUES ('2','0','Inbox',2), ('99','0','Gone',1)")
    c.db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 ("99", "m", "gone", "", "", "", "", 0, 1, "[]", "old"))
    c.db.execute("INSERT OR REPLACE INTO meta VALUES ('folder_key','stale')")
    c.db.commit()
    names = [f["name"] for f in c.folders(refresh=True)]
    assert names == ["Inbox"]
    assert c.db.execute("SELECT COUNT(*) FROM messages WHERE folder='99'").fetchone()[0] == 0


def test_change_updates_only_the_fields_the_server_sent(tmp_path):
    def handler(req: httpx.Request) -> httpx.Response:
        change = E("AirSync:Change", E("AirSync:ServerId", value="m1"),
                   E("AirSync:ApplicationData", E("Email:Subject", value="Edited draft")))
        body = E("AirSync:Sync", E("AirSync:Collections", E("AirSync:Collection",
                 E("AirSync:SyncKey", value="k2"), E("AirSync:CollectionId", value="2"),
                 E("AirSync:Status", value="1"), E("AirSync:Commands", change))))
        return httpx.Response(200, content=encode(body))

    c = Eas(USER, PW, host="https://exmail.test", directory=tmp_path, transport=httpx.MockTransport(handler))
    c.db.execute(
        "INSERT INTO folders(id,parent,name,type,synckey,complete,synced_at,window) VALUES (?,?,?,?,?,?,?,?)",
        ("2", "0", "Inbox", 2, "k1", 0, 0, ""))
    c.db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 ("2", "m1", "Old subject", "me@bnbu.edu.cn", "a@bnbu.edu.cn", "", "2026-12-01T00:00:00.000Z",
                  0, 1, "[]", "keep this body"))
    c.db.commit()
    assert c.sync_folder("2", max_age=0)["synced"] is True
    row = c.db.execute("SELECT subject, body, recipients, synckey FROM messages JOIN folders ON folders.id=messages.folder").fetchone()
    assert row[0] == "Edited draft" and row[1] == "keep this body" and row[2] == "a@bnbu.edu.cn"
    assert row[3] == "k2"


def test_quoted_display_name_survives_reply(tmp_path):
    assert parseaddr(mail._addrs('"Doe, Jane" <jane@bnbu.edu.cn>')[0]) == ("Doe, Jane", "jane@bnbu.edu.cn")
    orig = EmailMessage()
    orig["From"] = '"Doe, Jane" <jane@bnbu.edu.cn>'
    orig["To"] = USER
    orig["Subject"] = "Hello"
    orig["Message-ID"] = "<jane@bnbu.edu.cn>"
    orig["Date"] = formatdate(localtime=False)
    orig.set_content("hi")
    fake = FakeServer(mime=orig.as_bytes())
    mail.set_client(_client(tmp_path, fake))
    preview = mail.mail_send(body="Thanks", reply_to_id="2:abc")
    assert preview["sent"] is False
    assert parseaddr(preview["preview"]["to"][0]) == ("Doe, Jane", "jane@bnbu.edu.cn")
    assert "SendMail" not in fake.commands()


def test_attached_email_is_saved_without_the_wrapper(tmp_path):
    inner = EmailMessage()
    inner["From"] = "inner@bnbu.edu.cn"
    inner["To"] = USER
    inner["Subject"] = "Inner subject"
    inner["Date"] = formatdate(localtime=False)
    inner["Message-ID"] = "<inner@bnbu.edu.cn>"
    inner.set_content("inside the attachment")
    outer = EmailMessage()
    outer["From"] = "teacher@bnbu.edu.cn"
    outer["To"] = USER
    outer["Subject"] = "Outer"
    outer["Date"] = formatdate(localtime=False)
    outer["Message-ID"] = "<outer@bnbu.edu.cn>"
    outer.set_content("see attached")
    outer.add_attachment(inner, filename="forward.eml")
    fake = FakeServer(mime=outer.as_bytes())
    mail.set_client(_client(tmp_path, fake))
    read = mail.mail_read("2:1")
    saved_size = read["attachments"][0]["size"]
    saved = mail.mail_download_attachment("2:1", "forward.eml", dest_dir=str(tmp_path / "out"))
    assert saved["bytes"] == saved_size
    opened = mail.parse_mime(Path(saved["saved_to"]).read_bytes())
    assert str(opened["Subject"]) == "Inner subject"
    assert "inside the attachment" in mail.plain_body(opened)


def test_cli_help_and_server_exposes_mail_tools(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0 and "mail" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exc:
        cli.main(["mail", "--help"])
    help_out = capsys.readouterr().out
    assert exc.value.code == 0
    for name in ("login", "logout", "sync", "list", "search", "read", "send"):
        assert name in help_out
    with pytest.raises(SystemExit) as exc:
        cli.main(["mail", "sync", "--help"])
    assert "--full" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exc:
        cli.main(["mail", "send", "--help"])
    assert "--confirm" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exc:
        cli.main(["mail"])
    assert exc.value.code != 0
    args = cli.build_parser().parse_args(["mail", "sync", "--full"])
    assert args.full is True and args.fn.__name__ == "mail_sync"
    args = cli.build_parser().parse_args(["mail", "send", "--to", "a@bnbu.edu.cn", "--subject", "s", "--body", "b"])
    assert args.confirm is False and args.to == ["a@bnbu.edu.cn"] and args.subject == "s"
    args = cli.build_parser().parse_args(["watch", "--once", "--mail-from", "@bnbu.edu.cn"])
    assert args.once is True and args.mail_from == "@bnbu.edu.cn"
    args = cli.build_parser().parse_args(["new-notices", "--mail-from", "@bnbu.edu.cn"])
    assert args.mail_from == "@bnbu.edu.cn" and args.fn.__name__ == "new_notices"
    listed = {t.name: t for t in build()._tool_manager.list_tools()}
    assert {"mail_list_folders", "mail_list", "mail_search", "mail_read", "mail_download_attachment",
            "mail_send", "mail_sync", "list_courses", "new_notices"} <= set(listed)
    desc = listed["mail_send"].description.lower()
    assert "confirm" in desc and "preview" in desc and "approv" in desc
    assert "confirm" in listed["mail_send"].parameters["properties"]
    assert all(name.startswith("mail_") for name in listed if name.startswith("mail"))

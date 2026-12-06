"""Account ownership, local cache permissions and mail response handling."""
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import httpx
import pytest

from portal_mcp.mail import tools as mail
from portal_mcp.mail import eas
from portal_mcp.mail.eas import Eas, MailError
from portal_mcp.mail.wbxml import E, encode


HOST = "https://mail.example.test"


def offline(req):
    pytest.fail("This operation should finish before making a network request.")


def mailbox(directory, address="a@example.test", handler=offline):
    return Eas(address, "fixture-password", host=HOST, directory=directory,
               transport=httpx.MockTransport(handler))


def test_contending_cache_client_waits_for_current_operation(tmp_path, monkeypatch):
    first = mailbox(tmp_path)
    second = mailbox(tmp_path)
    # Existing Windows releases wrote a byte in this file. Upgrade in place.
    (tmp_path / "sync.lock").write_bytes(b"\0")
    attempting, finished = Event(), Event()
    lock_file = eas._lock_file

    def wait_for_lock(handle):
        attempting.set()
        lock_file(handle)

    def read_owner():
        try:
            with second.locked_account_cache():
                return second._meta("account")
        finally:
            finished.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with first.locked_account_cache():
            monkeypatch.setattr(eas, "_lock_file", wait_for_lock)
            pending = pool.submit(read_owner)
            assert attempting.wait(5)
            assert not finished.wait(0.2)
        assert pending.result(timeout=10).startswith("a@example.test\n")


@pytest.mark.parametrize(("operation", "args", "kwargs"), [
    (mail.mail_list_folders, (), {}),
    (mail.mail_list, (), {}),
    (mail.mail_search, ("lecture",), {}),
    (mail.mail_read, ("2:1",), {}),
    (mail.mail_download_attachment, ("2:1", "lecture.pdf"), {}),
    (mail.mail_send, (), {"to": "a@example.test", "subject": "Preview"}),
    (mail.mail_send, (), {"to": "a@example.test", "subject": "Fixture", "confirm": True}),
    (mail.mail_sync, (), {}),
])
def test_rebound_cache_rejects_tool_before_read_or_transport(tmp_path, monkeypatch, operation, args, kwargs):
    first = mailbox(tmp_path)
    second = mailbox(tmp_path, "b@example.test")
    monkeypatch.setattr(mail, "_client", first)
    with pytest.raises(MailError, match="another account"):
        operation(*args, **kwargs)
    assert second._meta("account").startswith("b@example.test\n")


def test_unlabelled_legacy_cache_resyncs_before_use(tmp_path):
    old = mailbox(tmp_path)
    with old.db as db:
        db.execute("DELETE FROM meta WHERE k='account'")
        db.execute("INSERT INTO meta VALUES ('folder_key','old'), ('policy_key','old')")
        db.execute("INSERT INTO folders (id,name) VALUES ('2','Inbox')")
        db.execute("INSERT INTO messages (folder,sid,subject) VALUES ('2','1','Lecture')")
    reopened = mailbox(tmp_path)
    assert reopened.db.execute("SELECT id FROM folders").fetchall() == []
    assert reopened.db.execute("SELECT sid FROM messages").fetchall() == []
    assert reopened._meta("folder_key") is None and reopened.policy_key == "0"
    assert reopened.device_id == old.device_id


@pytest.mark.skipif(os.name != "posix", reason="Windows cache files inherit the user's ACL")
def test_existing_and_new_sqlite_sidecars_are_private(tmp_path):
    first = mailbox(tmp_path)
    paths = [tmp_path / ("cache.sqlite3" + suffix) for suffix in ("", "-wal", "-shm")]
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in paths)
    for path in paths:
        path.chmod(0o644)
    second = mailbox(tmp_path)
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in paths)
    assert first.device_id == second.device_id


@pytest.mark.parametrize("url", ["http://mail.example.test", "http://192.168.1.50"])
def test_remote_mail_hosts_require_tls(tmp_path, url):
    with pytest.raises(MailError, match="HTTPS"):
        Eas("user@example.test", "fixture-password", host=url, directory=tmp_path)
    assert not (tmp_path / "cache.sqlite3").exists()


@pytest.mark.parametrize("url", ["http://localhost:8800", "http://127.0.0.1:8800", "http://[::1]:8800"])
def test_loopback_mail_transport_remains_available(tmp_path, url):
    assert Eas("user@example.test", "fixture-password", host=url, directory=tmp_path).host == url


def test_truncated_response_is_not_a_complete_document(tmp_path):
    full = encode(E("AirSync:Sync", E("AirSync:Status", value="1")))
    client = mailbox(tmp_path, handler=lambda req: httpx.Response(200, content=full[:-1]))
    with pytest.raises(MailError, match="invalid ActiveSync response"):
        client.post("Sync", E("AirSync:Sync"))


def test_unrelated_response_is_not_send_confirmation(tmp_path):
    response = encode(E("AirSync:Sync", E("AirSync:Status", value="1")))
    client = mailbox(tmp_path, handler=lambda req: httpx.Response(200, content=response))
    with pytest.raises(MailError, match="Check Sent"):
        client.send_mime(b"Subject: Fixture\r\n\r\nFixture")


def test_provision_error_does_not_retry_send_as_raw_mime(tmp_path):
    commands = []

    def handler(request):
        command = request.url.params["Cmd"]
        commands.append(command)
        return httpx.Response(449 if command == "SendMail" else 400)

    client = mailbox(tmp_path, handler=handler)
    with pytest.raises(MailError, match="Provision: HTTP 400"):
        client.send_mime(b"Subject: Fixture\r\n\r\nFixture")
    assert commands == ["SendMail", "Provision"]


def test_unconfirmed_network_delivery_is_not_retried(tmp_path):
    commands = []

    def handler(request):
        commands.append(request.url.params["Cmd"])
        raise httpx.ReadTimeout("fixture")

    client = mailbox(tmp_path, handler=handler)
    with pytest.raises(MailError, match="Check Sent"):
        client.send_mime(b"Subject: Fixture\r\n\r\nFixture")
    assert commands == ["SendMail"]

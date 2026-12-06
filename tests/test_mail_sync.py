"""Mail pages, sync keys and completeness must agree across failures and retries."""
import sqlite3
import time
from contextlib import closing

import httpx
import pytest

from portal_mcp.mail import eas
from portal_mcp.mail.eas import Eas, MailError
from portal_mcp.mail.wbxml import E, decode, encode


@pytest.fixture
def mailbox(tmp_path):
    replies = []
    requests = []

    def respond(request):
        cmd = request.url.params["Cmd"]
        node = decode(request.content)
        collection = node.find("Collections").find("Collection") if cmd == "Sync" else node
        requests.append((cmd, collection.text("SyncKey")))
        reply = replies.pop(0)
        return httpx.Response(200, content=encode(reply) if reply is not None else b"")

    client = Eas("student@example.test", "test", host="https://mail.test", directory=tmp_path,
                 transport=httpx.MockTransport(respond))
    with client.db:
        client.db.execute("INSERT INTO folders(id, name, type) VALUES ('inbox', 'Inbox', 2)")
    try:
        yield client, replies, requests
    finally:
        client.http.close()
        client.db.close()


def sync(key, *changes, more=False, folder="inbox"):
    return E("AirSync:Sync", E("AirSync:Collections", E("AirSync:Collection",
             E("AirSync:CollectionId", value=folder), E("AirSync:Status", value="1"),
             E("AirSync:SyncKey", value=key) if key is not None else None,
             E("AirSync:MoreAvailable") if more else None,
             E("AirSync:Commands", *changes) if changes else None)))


def add(sid, read="0"):
    return E("AirSync:Add", E("AirSync:ServerId", value=sid),
             E("AirSync:ApplicationData", E("Email:Read", value=read)))


def folder_sync(key, *changes):
    return E("FolderHierarchy:FolderSync", E("FolderHierarchy:Status", value="1"),
             E("FolderHierarchy:SyncKey", value=key) if key is not None else None,
             E("FolderHierarchy:Changes", *changes))


def state(client):
    return client.db.execute("SELECT synckey, complete FROM folders WHERE id='inbox'").fetchone()


def ids(client):
    return [sid for (sid,) in client.db.execute("SELECT sid FROM messages ORDER BY sid")]


def test_empty_initial_sync_fails_once_but_later_empty_sync_is_valid(mailbox):
    client, replies, requests = mailbox
    replies.append(None)
    with pytest.raises(MailError, match="Initial Sync"):
        client.sync_folder("inbox")
    assert state(client) == ("0", 0)
    replies.extend([sync("k1"), None])
    client.sync_folder("inbox")
    assert state(client) == ("k1", 1)
    assert requests == [("Sync", "0"), ("Sync", "0"), ("Sync", "k1")]


@pytest.mark.parametrize("reply", [sync(None, add("bad")), sync("", add("bad")),
                                   sync("0"), sync("k1", add("bad"), more=True),
                                   sync("k2", add("bad"), folder="different")],
                         ids=["missing-key", "empty-key", "zero-key", "unchanged-more", "wrong-folder"])
def test_unusable_page_preserves_checkpoint(mailbox, reply):
    client, replies, _ = mailbox
    replies.extend([sync("k1"), reply])
    with pytest.raises(MailError):
        client.sync_folder("inbox")
    assert state(client) == ("k1", 0)
    assert ids(client) == []
    replies.append(sync("k2", add("good")))
    assert client.sync_folder("inbox")["synced"]
    assert ids(client) == ["good"]


def test_page_limit_releases_lock_and_resumes_from_last_page(mailbox, monkeypatch):
    client, replies, requests = mailbox
    monkeypatch.setattr(eas, "MAX_SYNC_PAGES", 2)
    replies.extend([sync("k1"), sync("k2", add("one"), more=True)])
    with pytest.raises(MailError, match="page limit"):
        client.sync_folder("inbox")
    assert state(client) == ("k2", 0)
    assert ids(client) == ["one"]
    assert client._lock_fh is None

    def finish(request):
        key = decode(request.content).find("Collections").find("Collection").text("SyncKey")
        assert key == "k2"
        return httpx.Response(200, content=encode(sync("k3", add("two"))))

    reopened = Eas(client.user, "test", host=client.host, directory=client.dir,
                   transport=httpx.MockTransport(finish))
    try:
        assert reopened.sync_folder("inbox")["synced"]
        assert ids(reopened) == ["one", "two"]
        assert state(reopened) == ("k3", 1)
    finally:
        reopened.http.close()
        reopened.db.close()
    assert requests == [("Sync", "0"), ("Sync", "k1")]


def test_bad_message_rolls_back_page_before_unrelated_cache_operation(mailbox):
    client, replies, requests = mailbox
    replies.extend([sync("k1"), sync("k2", add("existing"))])
    client.sync_folder("inbox")
    replies.extend([sync("k3", add("page1"), more=True),
                    sync("k4", add("partial"), add("bad", read="invalid"))])
    with pytest.raises(MailError, match="numeric"):
        client.sync_folder("inbox", max_age=0)
    assert state(client) == ("k3", 0)
    assert not client.db.in_transaction
    assert ids(client) == ["existing", "page1"]
    replies.append(folder_sync("fk1", E("FolderHierarchy:Add", E("FolderHierarchy:ServerId", value="inbox"),
                                      E("FolderHierarchy:Type", value="2"),
                                      E("FolderHierarchy:DisplayName", value="Inbox"))))
    client.folders(refresh=True)
    with closing(sqlite3.connect(client.dir / "cache.sqlite3")) as observer:
        assert observer.execute("SELECT COUNT(*) FROM messages").fetchone() == (2,)
    replies.append(sync("k4", add("retry")))
    assert client.sync_folder("inbox")["synced"]
    assert requests[-1] == ("Sync", "k3")
    assert ids(client) == ["existing", "page1", "retry"]


@pytest.mark.parametrize("invalid_key", [None, ""])
def test_incomplete_key_from_older_cache_rebuilds_even_when_marked_fresh(mailbox, invalid_key):
    client, replies, requests = mailbox
    with client.db:
        client.db.execute("UPDATE folders SET synckey=?, complete=1, window='all', synced_at=?",
                          (invalid_key, time.time()))
        client.db.execute("INSERT INTO messages(folder,sid) VALUES ('inbox','stale')")
    replies.extend([sync("k1"), sync("k2", add("fresh"))])
    assert client.sync_folder("inbox") == {"window": "all", "synced": True}
    assert ids(client) == ["fresh"]
    assert requests == [("Sync", "0"), ("Sync", "k1")]


@pytest.mark.parametrize("new_key", [None, "fk2"])
def test_bad_folder_snapshot_rolls_back_deletions_and_key(mailbox, new_key):
    client, replies, _ = mailbox
    with client.db:
        client.db.execute("INSERT INTO meta VALUES ('folder_key','fk1')")
        client.db.execute("INSERT INTO messages(folder,sid) VALUES ('inbox','keep')")
    delete = E("FolderHierarchy:Delete", E("FolderHierarchy:ServerId", value="inbox"))
    bad = E("FolderHierarchy:Add", E("FolderHierarchy:ServerId", value="other"),
            E("FolderHierarchy:Type", value="invalid"))
    replies.append(folder_sync(new_key, delete, bad))
    with pytest.raises(MailError):
        client.folders(refresh=True)
    assert client._meta("folder_key") == "fk1"
    assert state(client) == ("0", 0)
    assert ids(client) == ["keep"]
    assert not client.db.in_transaction


def test_hierarchy_refresh_removes_folder_during_message_sync(mailbox):
    client, replies, _ = mailbox
    status12 = E("AirSync:Sync", E("AirSync:Collections", E("AirSync:Collection", E("AirSync:Status", value="12"))))
    replies.extend([status12, folder_sync("fk1")])
    with pytest.raises(MailError, match="no longer in the mailbox"):
        client.sync_folder("inbox")


@pytest.mark.parametrize("reply", [
    E("AirSync:Sync", E("AirSync:Status", value="1"), E("AirSync:SyncKey", value="fk2")),
    E("FolderHierarchy:FolderSync", E("AirSync:Status", value="1"), E("AirSync:SyncKey", value="fk2")),
    folder_sync("fk2", E("FolderHierarchy:Count", value="1")),
    folder_sync("fk2", E("FolderHierarchy:Count", value="invalid")),
    folder_sync("fk2", E("AirSync:Add")),
], ids=["wrong-root", "wrong-namespace", "missing-changes", "invalid-count", "wrong-change"])
def test_invalid_full_hierarchy_cannot_prune_cached_folders(mailbox, reply):
    client, replies, _ = mailbox
    replies.append(reply)
    with pytest.raises(MailError):
        client.folders(refresh=True)
    assert state(client) == ("0", 0)
    assert client._meta("folder_key") is None


def test_unchanged_hierarchy_key_only_accepts_no_changes(mailbox):
    client, replies, _ = mailbox
    client._meta("folder_key", "fk1")
    replies.extend([folder_sync("fk1", E("FolderHierarchy:Delete", E("FolderHierarchy:ServerId", value="inbox"))),
                    folder_sync("fk1", E("FolderHierarchy:Count", value="0")),
                    E("FolderHierarchy:FolderSync", E("FolderHierarchy:Status", value="1"),
                      E("FolderHierarchy:SyncKey", value="fk1"))])
    with pytest.raises(MailError, match="unchanged SyncKey"):
        client.folders(refresh=True)
    for _ in range(2):
        assert [f["id"] for f in client.folders(refresh=True)] == ["inbox"]


def test_wrong_sync_envelope_cannot_commit_messages(mailbox):
    client, replies, _ = mailbox
    wrong = E("ItemOperations:ItemOperations", *sync("k2", add("bad")).children)
    replies.extend([sync("k1"), wrong])
    with pytest.raises(MailError, match="Sync response root"):
        client.sync_folder("inbox")
    assert state(client) == ("k1", 0)
    assert ids(client) == []

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from portal_mcp._files import open_exclusive_binary
from portal_mcp.notice_state import _sqlite_uri, ack, scan_since, pending, process


DAY = 86400
NOW = 2_000_000_000


@pytest.fixture()
def config(tmp_path, monkeypatch):
    path = tmp_path / "config"
    monkeypatch.setenv("ISPACE_CONFIG_DIR", str(path))
    return path


def item(key, ts=NOW):
    return {"key": key, "ts": ts, "title": key}


def test_preview_and_legacy_state(config):
    notice = item("first")
    assert process("A", "notice", [notice, notice], NOW, mark_seen=False, desktop=True) == (True, [notice])
    assert scan_since("A", "notice") is None
    assert pending(["A"]) == []
    ack([])
    assert not config.exists()

    config.mkdir()
    legacy = config / "notice_state.json"
    legacy.write_text('{"seen":{"first":123}}', encoding="utf-8")
    assert process("A", "notice", [notice], NOW) == (True, [notice])
    assert process("A", "notice", [notice], NOW, mark_seen=False) == (False, [])
    assert legacy.read_text(encoding="utf-8") == '{"seen":{"first":123}}'
    if os.name == "posix":
        assert (config / "notice_state.sqlite3").stat().st_mode & 0o077 == 0


def test_sqlite_uses_wal_and_tightens_existing_permissions(config):
    config.mkdir()
    path = config / "notice_state.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    if os.name == "posix":
        config.chmod(0o755)
        path.chmod(0o644)
    process("A", "notice", [item("first")], NOW)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    if os.name == "posix":
        assert config.stat().st_mode & 0o777 == 0o700
        assert path.stat().st_mode & 0o777 == 0o600


def test_sqlite_unc_uri_encodes_path_and_uses_empty_authority():
    if os.name == "nt":
        path = Path(r"\\server\share\My # state\notice_state.sqlite3")
    else:
        path = SimpleNamespace(as_uri=lambda: "file://server/share/My%20%23%20state/notice_state.sqlite3")
    assert _sqlite_uri(path, False) == "file://///server/share/My%20%23%20state/notice_state.sqlite3?mode=ro"


def test_exclusive_create_and_db_init_reject_dangling_symlink(config):
    config.mkdir()
    link, target = config / "notice_state.sqlite3", config / "missing.sqlite3"
    try:
        link.symlink_to(target)
    except OSError as exc:
        if os.name == "nt" and exc.winerror == 1314:
            pytest.skip("Creating Windows symlinks requires Developer Mode or SeCreateSymbolicLinkPrivilege")
        raise
    with pytest.raises(FileExistsError):
        open_exclusive_binary(link)
    with pytest.raises(OSError, match="symbolic link"):
        process("A", "notice", [item("first")], NOW)
    assert link.is_symlink() and not target.exists()


def test_mail_baseline_and_filter_follow_account(config):
    process("A", "mail", [], NOW - 30 * DAY, fixed_baseline=True)
    recent, edge, old = item("recent"), item("edge", NOW - 7 * DAY), item("old", NOW - 7 * DAY - 1)
    skipped = item("sender excluded")
    batch = [recent, edge, old, skipped]
    assert process("B", "mail", batch, NOW, fixed_baseline=True,
                   eligible=lambda mail: mail != skipped) == (True, [recent, edge])
    assert process("A", "mail", batch, NOW, fixed_baseline=True) == (False, batch)
    assert process("B", "mail", batch, NOW, fixed_baseline=True) == (False, [])
    from_cache = item("later cache addition", NOW - 12 * DAY)
    assert process("B", "mail", [from_cache], NOW + DAY, fixed_baseline=True) == (False, [])
    assert process("A", "mail", [from_cache], NOW + DAY, fixed_baseline=True) == (False, [from_cache])
    assert process("B", "notice", [recent], NOW) == (True, [recent])
    assert process("B", "notice", [old], NOW + DAY) == (False, [old])


def test_partial_and_preview_preserve_scan_boundary(config):
    a, b = item("a"), item("b")
    assert process("A", "notice", [a], NOW, complete=False, checkpoint=NOW) == (True, [a])
    assert scan_since("A", "notice") == NOW - 7 * DAY
    assert process("A", "notice", [a, b], NOW, mark_seen=False, checkpoint=NOW) == (True, [b])
    assert scan_since("A", "notice") == NOW - 7 * DAY
    assert process("A", "notice", [a, b], NOW, checkpoint=NOW) == (True, [b])
    process("A", "notice", [], NOW + DAY, complete=False, checkpoint=NOW + DAY)
    process("A", "notice", [], NOW - 1, checkpoint=NOW - 1)
    assert scan_since("A", "notice") == NOW
    assert scan_since("B", "notice") is None
    assert scan_since("A", "message") is None


def test_retention_uses_last_confirmed_observation(config):
    visible, previewed, absent = item("visible"), item("previewed"), item("absent")
    process("A", "notice", [visible, previewed, absent], NOW)
    process("A", "notice", [previewed], NOW + 119 * DAY, mark_seen=False)
    assert process("A", "notice", [visible], NOW + 120 * DAY, complete=False) == (False, [])
    assert process("A", "notice", [absent], NOW + 120 * DAY + 900) == (False, [])
    assert process("A", "notice", [visible, previewed, absent], NOW + 121 * DAY) == (False, [previewed])


def test_concurrent_claims_and_deadlines(config):
    gate = Barrier(3)

    def claim(source):
        gate.wait(timeout=10)
        return process("A", source, [item("same-id")], NOW, first_days=None, desktop=True)

    with ThreadPoolExecutor(max_workers=3) as pool:
        notice1, notice2, due = list(pool.map(claim, ["notice", "notice", "deadline"]))
    assert sorted([len(notice1[1]), len(notice2[1])]) == [0, 1]
    assert due == (True, [item("same-id")])
    assert len(pending(["A"])) == 2
    assert process("A", "deadline", [item("same-id")], NOW, first_days=None) == (False, [])
    assert process("A", "notice", [item("same-id")], NOW) == (False, [])


def test_pending_is_scoped_and_ack_preserves_new_entries(config):
    for account in ["A", "B"]:
        process(account, "mail", [item("mail")], NOW, desktop=True)
    old = pending(["A"])
    assert len(old) == 1 and old[0][1] == "mail"
    process("A", "mail", [], NOW + 121 * DAY)
    assert pending(["A"]) == old
    process("A", "deadline", [{"key": "1", "name": "Essay"}], NOW, first_days=None, desktop=True)
    ack([old[0][0]])
    assert [title for _, title in pending(["A"])] == ["Due soon: Essay"]
    assert [title for _, title in pending(["B"])] == ["mail"]
    ack(i for i, _ in pending(["A", "B"]))
    process("A", "mail", [item("new")], NOW, desktop=True)
    ack([old[0][0]])
    assert [title for _, title in pending(["A", "B"])] == ["new"]

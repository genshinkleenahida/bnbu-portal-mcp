"""Exchange ActiveSync client for Tencent Enterprise Mail, plus a local SQLite cache.

Protocol 14.0 at https://ex.exmail.qq.com (ex.qq.com answers OPTIONS but rejects these POSTs).
The server has no Search command, so search runs over the cache. Sync keys live in the same database.

The default window is the ActiveSync "3 months" filter (there is no exact 90-day value).
A full sync uses filter 0 and replaces that folder's sync state.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import secrets
import sqlite3
import sys
import threading
import time
from pathlib import Path

import httpx

from .. import __version__
from ..client import ISpaceError, config_dir, service_url
from .wbxml import E, Node, decode, encode

# Enterprise exmail. ex.qq.com is a different host and rejects ActiveSync POSTs.
DEFAULT_HOST = "https://ex.exmail.qq.com"
EAS_VERSION = "14.0"
DEVICE_TYPE = "ExmailMCP"  # the device type the live server accepted; not a user identifier
KEYRING_SERVICE = "portal-mcp-mail"  # entries: "username" (full address) and "password"
MAIL_FOLDER_TYPES = {1, 2, 3, 4, 5, 6, 12}
BODY_CACHE_CHARS = 20000
FILTER_ALL = "0"
FILTER_90D = "6"  # MS-ASCMD FilterType 6 = 3 months, the closest value to 90 days
WINDOW_ALL = "all"
WINDOW_90D = "90d"
MAX_SYNC_PAGES = 100  # One call can checkpoint up to 100 pages before yielding the lock.


class MailError(ISpaceError):
    """A mail failure whose message is safe to show (no password)."""


class MailNotConfigured(MailError):
    """No mail account is configured."""


class _HTTPStatus(MailError):
    def __init__(self, command: str, status: int):
        self.command, self.status = command, status
        super().__init__(f"{command}: HTTP {status}")


class _Restart(Exception):
    pass


def mail_dir() -> Path:
    """Parent of every mailbox cache. Delete this folder to wipe every local copy."""
    d = config_dir() / "mail"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _account_identity(user: str, host: str) -> str:
    return f"{user.strip().lower()}\n{host}"


def account_key(user: str, host: str) -> str:
    return hashlib.sha256(_account_identity(user, host).encode()).hexdigest()[:20]


def account_dir(user: str, host: str) -> Path:
    """One cache per address and server. The directory name is a hash, not the address."""
    d = mail_dir() / account_key(user, host)
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def get_credentials() -> tuple[str, str]:
    """EXMAIL_USER / EXMAIL_PASSWORD first (both required), then the OS keychain (`portal-mcp mail login`)."""
    u, p = os.environ.get("EXMAIL_USER"), os.environ.get("EXMAIL_PASSWORD")
    if u or p:
        if not (u and p):
            raise MailError("Set both EXMAIL_USER and EXMAIL_PASSWORD.")
        return u, p
    import keyring
    try:
        u, p = (keyring.get_password(KEYRING_SERVICE, k) for k in ("username", "password"))
    except keyring.errors.NoKeyringError:
        u = p = None
    except Exception as exc:
        raise MailError(f"Could not read the mail keychain ({type(exc).__name__}).") from None
    if not u and not p:
        raise MailNotConfigured("No mail credentials. Run `portal-mcp mail login`, or set EXMAIL_USER and EXMAIL_PASSWORD.")
    if not (u and p):
        raise MailError("Incomplete mail credentials in the keychain. Run `portal-mcp mail login`.")
    return u, p


def host_from_env() -> str:
    return (os.environ.get("EXMAIL_HOST") or DEFAULT_HOST).rstrip("/")


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS folders (
    id TEXT PRIMARY KEY, parent TEXT, name TEXT, type INTEGER,
    synckey TEXT DEFAULT '0', complete INTEGER DEFAULT 0, synced_at REAL DEFAULT 0,
    window TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS messages (
    folder TEXT, sid TEXT, subject TEXT, sender TEXT, recipients TEXT, cc TEXT,
    date_utc TEXT, is_read INTEGER, importance INTEGER, attachments TEXT, body TEXT,
    PRIMARY KEY (folder, sid));
CREATE INDEX IF NOT EXISTS msg_date ON messages(folder, date_utc);
"""


def _lock_file(fh) -> None:
    if sys.platform == "win32":
        import msvcrt
        fh.seek(0)
        if fh.read(1) != b"\0":
            fh.seek(0)
            fh.write(b"\0")
            fh.flush()
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
    else:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)


def _unlock_file(fh) -> None:
    if sys.platform == "win32":
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class Eas:
    def __init__(self, user: str, password: str, host: str | None = None, directory: Path | None = None,
                 transport: httpx.BaseTransport | None = None):
        self.user, self._password = user, password
        self.host = service_url(host or host_from_env(), MailError)
        self.dir = Path(directory) if directory is not None else account_dir(user, self.host)
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self._thread_lock = threading.RLock()
        self._lock_depth = 0
        self._lock_fh = None
        self._tl = threading.local()
        with self._flock():
            self._harden_db()
            self.db.executescript(SCHEMA)
            self._bind_account()
            self.device_id = self._meta("device_id") or self._meta("device_id", "pm" + secrets.token_hex(8))
            self.policy_key = self._meta("policy_key") or "0"
        if not self.device_id or len(self.device_id) > 32 or not self.device_id.replace("-", "").isalnum():
            raise MailError("Stored device id is unusable; delete the mail config folder and sync again.")
        self.http = httpx.Client(timeout=120, transport=transport, trust_env=not self.host.lower().startswith("http://"),
                                 headers={"User-Agent": f"portal-mcp/{__version__}"})

    def _bind_account(self) -> None:
        """Caller holds the sync lock. A different address or server must not see the previous mailbox."""
        ident = _account_identity(self.user, self.host)
        if self._meta("account") == ident:
            return
        # An unlabelled cache also has no proven owner. Rebuild it from the server.
        with self.db as db:
            db.execute("DELETE FROM messages")
            db.execute("DELETE FROM folders")
            db.execute("DELETE FROM meta WHERE k IN ('folder_key', 'policy_key')")
            db.execute("INSERT OR REPLACE INTO meta VALUES ('account', ?)", (ident,))

    @contextlib.contextmanager
    def locked_account_cache(self):
        """Keep one operation and its cache reads bound to the same account."""
        with self._flock():
            if self._meta("account") != _account_identity(self.user, self.host):
                raise MailError("The mailbox cache now belongs to another account. Reopen the mailbox client.")
            yield self

    def _harden_db(self) -> None:
        # SQLite derives new journal/WAL permissions from the main file. Set its
        # mode before opening SQLite and also repair sidecars from older releases.
        db_path = self.dir / "cache.sqlite3"
        os.close(os.open(db_path, os.O_CREAT | os.O_WRONLY, 0o600))
        if os.name == "posix":
            db_path.chmod(0o600)
            for suffix in ("-wal", "-shm", "-journal"):
                with contextlib.suppress(FileNotFoundError):
                    db_path.with_name(db_path.name + suffix).chmod(0o600)

    @property
    def db(self) -> sqlite3.Connection:
        c = getattr(self._tl, "c", None)
        if c is None:
            c = sqlite3.connect(self.dir / "cache.sqlite3", timeout=60)
            c.execute("PRAGMA journal_mode=WAL")
            self._tl.c = c
        return c

    @contextlib.contextmanager
    def _flock(self):
        """One sync state per folder. Re-entrant so a Sync recovery can refresh the folder tree."""
        with self._thread_lock:
            if self._lock_depth == 0:
                fh = open(self.dir / "sync.lock", "a+b")
                try:
                    _lock_file(fh)
                except Exception:
                    fh.close()
                    raise
                self._lock_fh = fh
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
                if self._lock_depth == 0 and self._lock_fh is not None:
                    _unlock_file(self._lock_fh)
                    self._lock_fh.close()
                    self._lock_fh = None

    def _meta(self, k: str, v: str | None = None) -> str | None:
        if v is None:
            r = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
            return r[0] if r else None
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, v))
        self.db.commit()
        return v

    def post(self, cmd: str, root: Node | None = None, raw: bytes | None = None, content_type: str | None = None,
             extra_params: dict | None = None, _retry: bool = True, version: str = EAS_VERSION) -> Node | None:
        with self.locked_account_cache():
            params = {"Cmd": cmd, "User": self.user, "DeviceId": self.device_id, "DeviceType": DEVICE_TYPE}
            params.update(extra_params or {})
            headers = {"MS-ASProtocolVersion": version, "X-MS-PolicyKey": self.policy_key,
                       "Content-Type": content_type or "application/vnd.ms-sync.wbxml"}
            body = raw if raw is not None else (encode(root) if root is not None else b"")
            try:
                r = self.http.post(self.host + "/Microsoft-Server-ActiveSync", params=params, content=body,
                                   headers=headers, auth=(self.user, self._password))
            except httpx.HTTPError as e:
                if cmd == "SendMail":
                    raise MailError(f"SendMail delivery unconfirmed ({type(e).__name__}). Check Sent before retrying.") from None
                raise MailError(f"Could not reach {self.host} ({type(e).__name__}).") from None
            if r.status_code == 401:
                raise MailError(
                    "Login rejected (HTTP 401). Check the address and password (`portal-mcp mail login`, "
                    "or EXMAIL_USER and EXMAIL_PASSWORD). If the mailbox uses secure login, use a "
                    "client-specific password (web mailbox: Settings → Account → client-specific password).")
            if r.status_code == 449 and _retry:
                self._provision()
                return self.post(cmd, root, raw, content_type, extra_params, _retry=False, version=version)
            if r.status_code != 200:
                raise _HTTPStatus(cmd, r.status_code)
            try:
                return decode(r.content)
            except (IndexError, ValueError):
                hint = " Check Sent before retrying." if cmd == "SendMail" else ""
                raise MailError(f"{cmd}: incomplete or invalid ActiveSync response.{hint}") from None

    def _provision(self) -> None:
        r1 = self.post("Provision", E("Provision:Provision", E("Provision:Policies", E("Provision:Policy",
                       E("Provision:PolicyType", value="MS-EAS-Provisioning-WBXML")))), _retry=False)
        if r1 is None or r1.find("Policies") is None or r1.find("Policies").find("Policy") is None:
            raise MailError("The server asked to provision this device but returned no policy.")
        key = r1.find("Policies").find("Policy").text("PolicyKey")
        r2 = self.post("Provision", E("Provision:Provision", E("Provision:Policies", E("Provision:Policy",
                       E("Provision:PolicyType", value="MS-EAS-Provisioning-WBXML"),
                       E("Provision:PolicyKey", value=key), E("Provision:Status", value="1")))), _retry=False)
        if r2 is None or r2.find("Policies") is None or r2.find("Policies").find("Policy") is None:
            raise MailError("Provisioning failed.")
        self.policy_key = r2.find("Policies").find("Policy").text("PolicyKey") or "0"
        self._meta("policy_key", self.policy_key)

    @staticmethod
    def _response_key(node: Node, command: str) -> str:
        namespace = node.tag.split(":", 1)[0]
        key = node.text(f"{namespace}:SyncKey")
        if not key or not key.strip() or key == "0":
            raise MailError(f"{command} returned no usable SyncKey.")
        return key

    def _sync_folders(self) -> None:
        """Caller holds the sync lock."""
        key = self._meta("folder_key") or "0"
        root = self.post("FolderSync", E("FolderHierarchy:FolderSync", E("FolderHierarchy:SyncKey", value=key)))
        if root is None:
            raise MailError("FolderSync returned an empty response.")
        fields = [n.tag for n in root.children]
        allowed = {"FolderHierarchy:Status", "FolderHierarchy:SyncKey", "FolderHierarchy:Changes"}
        if root.tag != "FolderHierarchy:FolderSync" or set(fields) - allowed or len(set(fields)) != len(fields):
            raise MailError("Unexpected FolderSync response structure.")
        status = root.text("FolderHierarchy:Status")
        if status == "9":  # invalid sync key
            self._meta("folder_key", "0")
            if key != "0":
                return self._sync_folders()
            raise MailError("FolderSync status 9")
        if status != "1":
            raise MailError(f"FolderSync status {status}")
        next_key = self._response_key(root, "FolderSync")
        ch = root.find("FolderHierarchy:Changes")
        changes = [n for n in ch.children if n.tag != "FolderHierarchy:Count"] if ch else []
        if ch and ch.find("FolderHierarchy:Count") is not None:
            try:
                count = int(ch.text("FolderHierarchy:Count", ""))
            except ValueError:
                raise MailError("FolderSync returned an invalid change Count.") from None
            if count != len(changes):
                raise MailError("FolderSync change Count does not match the returned changes.")
        if changes and next_key == key:
            raise MailError("FolderSync returned changes with an unchanged SyncKey.")
        with self.db:
            self._apply_folder_changes(changes, full_snapshot=key == "0")
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('folder_key', ?)", (next_key,))

    def _apply_folder_changes(self, changes: list[Node], full_snapshot: bool) -> None:
        seen = set()
        for n in changes:
            if n.tag not in ("FolderHierarchy:Add", "FolderHierarchy:Update", "FolderHierarchy:Delete"):
                raise MailError("FolderSync returned an unexpected change.")
            sid = n.text("FolderHierarchy:ServerId")
            if not sid:
                raise MailError(f"FolderSync {n.name} is missing ServerId.")
            if n.name in ("Add", "Update"):
                try:
                    folder_type = int(n.text("FolderHierarchy:Type", ""))
                except ValueError:
                    raise MailError(f"FolderSync {n.name} has an invalid folder Type.") from None
                seen.add(sid)
                self.db.execute(
                    "INSERT INTO folders(id,parent,name,type) VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                    "parent=excluded.parent, name=excluded.name, type=excluded.type",
                    (sid, n.text("FolderHierarchy:ParentId"), n.text("FolderHierarchy:DisplayName"), folder_type))
            else:
                self._drop_folder(sid)
        if full_snapshot:
            # A zero key is a full snapshot. Removals are not replayed as Delete commands.
            for (fid,) in self.db.execute("SELECT id FROM folders").fetchall():
                if fid not in seen:
                    self._drop_folder(fid)

    def _drop_folder(self, fid: str) -> None:
        self.db.execute("DELETE FROM messages WHERE folder=?", (fid,))
        self.db.execute("DELETE FROM folders WHERE id=?", (fid,))

    def folders(self, refresh: bool = False) -> list[dict]:
        with self.locked_account_cache():
            if refresh or not self.db.execute("SELECT 1 FROM folders LIMIT 1").fetchone():
                self._sync_folders()
            rows = self.db.execute("SELECT id,parent,name,type FROM folders ORDER BY CAST(id AS INTEGER)").fetchall()
        return [dict(id=r[0], parent=r[1], name=r[2], type=r[3]) for r in rows]

    def mail_folders(self) -> list[dict]:
        return [f for f in self.folders() if f["type"] in MAIL_FOLDER_TYPES]

    def resolve_folder(self, name: str | None) -> dict:
        """Folder by id, display name, or a common alias (inbox, sent, drafts, trash, ...)."""
        mail = self.mail_folders()
        name = (name or "Inbox").strip()
        aliases = {"inbox": 2, "drafts": 3, "draft": 3, "trash": 4, "deleted": 4, "deleted items": 4, "sent": 5,
                   "sent items": 5, "sent mail": 5, "outbox": 6}
        for f in mail:
            if f["id"] == name or (f["name"] or "").lower() == name.lower():
                return f
        t = aliases.get(name.lower())
        for f in mail:
            if f["type"] == t:
                return f
        raise MailError(f"Unknown folder {name!r}. Available: {[f['name'] for f in mail]}")

    def window_of(self, fid: str) -> str:
        with self.locked_account_cache():
            row = self.db.execute("SELECT window FROM folders WHERE id=?", (fid,)).fetchone()
            return row[0] if row and row[0] else ""

    def _sync_request(self, key: str, fid: str, window: int, filter_type: str) -> Node:
        coll = [E("AirSync:SyncKey", value=key), E("AirSync:CollectionId", value=fid)]
        if key == "0":
            # The first round trip only mints a sync key. Options go on the following requests.
            coll.insert(0, E("AirSync:Class", value="Email"))
        else:
            coll += [E("AirSync:GetChanges"), E("AirSync:WindowSize", value=str(window)),
                     E("AirSync:Options", E("AirSync:FilterType", value=filter_type),
                       E("AirSync:MIMESupport", value="0"),
                       E("AirSyncBase:BodyPreference", E("AirSyncBase:Type", value="1"),
                         E("AirSyncBase:TruncationSize", value=str(BODY_CACHE_CHARS))))]
        return E("AirSync:Sync", E("AirSync:Collections", E("AirSync:Collection", *coll)))

    def _page(self, fid: str, filter_type: str) -> bool:
        """Commit one page and its checkpoint together. Return True if another request is needed."""
        row = self.db.execute("SELECT synckey FROM folders WHERE id=?", (fid,)).fetchone()
        if row is None:
            raise MailError(f"Folder {fid} is no longer in the mailbox.")
        key = row[0]
        root = self.post("Sync", self._sync_request(key, fid, 100, filter_type))
        if root is None:
            if key == "0":
                raise MailError(f"Initial Sync returned an empty response for folder {fid}.")
            return False  # An empty incremental response means no pending changes.
        if root.tag != "AirSync:Sync":
            raise MailError("Unexpected Sync response root.")
        colls = root.find("AirSync:Collections")
        coll = colls.find("AirSync:Collection") if colls is not None else None
        if coll is None:
            raise MailError(f"Sync failed (status {root.text('Status')})")
        status = coll.text("AirSync:Status")
        response_fid = coll.text("AirSync:CollectionId")
        if response_fid != fid and (response_fid is not None or status == "1"):
            raise MailError(f"Sync returned the wrong collection for folder {fid}.")
        if status in ("3", "8", "12"):  # invalid key / object not found / hierarchy changed
            if status == "12":
                self._sync_folders()
            self._reset_folder(fid)
            raise _Restart(status)
        if status != "1":
            raise MailError(f"Sync status {status} for folder {fid}")
        next_key = self._response_key(coll, "Sync")
        commands = coll.find("AirSync:Commands")
        more = coll.find("AirSync:MoreAvailable") is not None
        if next_key == key and (more or (commands and commands.children)):
            raise MailError(f"Sync made no progress for folder {fid} (unchanged SyncKey).")
        with self.db:
            self._apply(fid, commands)
            self.db.execute("UPDATE folders SET synckey=? WHERE id=?", (next_key, fid))
        return key == "0" or more

    def _run(self, fid: str, filter_type: str, window: str) -> None:
        self.db.execute("UPDATE folders SET complete=0, window=? WHERE id=?", (window, fid))
        self.db.commit()
        restarts = 0
        for _ in range(MAX_SYNC_PAGES):
            try:
                if not self._page(fid, filter_type):
                    break
            except _Restart as e:
                restarts += 1
                if restarts > 2:
                    raise MailError(f"Sync status {e} for folder {fid}") from None
        else:
            raise MailError(f"Sync reached the {MAX_SYNC_PAGES}-page limit for folder {fid}; "
                            "sync again to continue from the saved key.")
        self.db.execute("UPDATE folders SET complete=1, window=?, synced_at=? WHERE id=?", (window, time.time(), fid))
        self.db.commit()

    def _reset_folder(self, fid: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM messages WHERE folder=?", (fid,))
            self.db.execute("UPDATE folders SET synckey='0', complete=0, synced_at=0 WHERE id=?", (fid,))

    def sync_folder(self, fid: str, full: bool = False, max_age: float = 20.0) -> dict:
        """Bring one folder's cache up to date. full=True downloads every message (filter 0).

        A folder already cached in full stays full when full=False, so a later list does not drop history.
        Switching from the 90-day window to full restarts that folder's sync key.
        """
        with self.locked_account_cache():
            row = self.db.execute(
                "SELECT synckey, complete, synced_at, window FROM folders WHERE id=?", (fid,)).fetchone()
            if row is None:
                raise MailError(f"Unknown folder id {fid}")
            key, complete, synced_at, window = row
            if full:
                target = WINDOW_ALL
            elif window == WINDOW_ALL:
                target = WINDOW_ALL
            else:
                target = WINDOW_90D
            if (window and window != target) or not key or not key.strip() or (key == "0" and complete):
                self._reset_folder(fid)
                complete, synced_at, window = 0, 0, ""
            if complete and window == target and (time.time() - (synced_at or 0)) < max_age:
                return {"window": target, "synced": False}
            self._run(fid, FILTER_ALL if target == WINDOW_ALL else FILTER_90D, target)
            return {"window": target, "synced": True}

    def sync_mailbox(self, full: bool = False, max_age: float = 0.0) -> dict:
        """Sync every mail folder. Inbox and Sent first, Deleted last."""
        with self.locked_account_cache():
            folders = self.folders(refresh=True)
            todo = sorted((f for f in folders if f["type"] in MAIL_FOLDER_TYPES),
                          key=lambda f: (f["type"] == 4, f["type"] != 2, f["type"] != 5))
            folders = []
            for f in todo:
                info = self.sync_folder(f["id"], full=full, max_age=max_age)
                n = self.db.execute("SELECT COUNT(*) FROM messages WHERE folder=?", (f["id"],)).fetchone()[0]
                folders.append({"id": f["id"], "name": f["name"], "window": info["window"], "messages": n})
            total = self.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            return {"requested": WINDOW_ALL if full else WINDOW_90D, "messages": total, "folders": folders}

    def _node_text(self, node: Node | None) -> str:
        if node is None or node.value is None:
            return ""
        if isinstance(node.value, bytes):
            return node.value.decode("utf-8", "replace")
        return str(node.value)

    def _message_patch(self, d: Node) -> dict:
        """Fields actually present on an Add or Change. Omitted fields are left out."""
        import json
        patch = {}
        for col, tag in (("subject", "Subject"), ("sender", "From"), ("recipients", "To"),
                         ("cc", "Cc"), ("date_utc", "DateReceived")):
            node = d.find(tag)
            if node is not None:
                patch[col] = self._node_text(node)
        if d.find("Read") is not None:
            patch["is_read"] = int(d.text("Read", "0") or 0)
        if d.find("Importance") is not None:
            patch["importance"] = int(d.text("Importance", "1") or 1)
        body = d.find("Body")
        if body is not None:
            patch["body"] = self._node_text(body.find("Data"))
        atts = d.find("Attachments")
        if atts is not None:
            patch["attachments"] = json.dumps([
                {"name": a.text("DisplayName") or a.text("AttName"),
                 "size": a.text("EstimatedDataSize") or a.text("AttSize")}
                for a in atts.children])
        return patch

    def _write_message(self, fid: str, sid: str, values: dict) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (fid, sid, values["subject"], values["sender"], values["recipients"], values["cc"],
             values["date_utc"], values["is_read"], values["importance"], values["attachments"], values["body"]))

    def _apply(self, fid: str, cmds: Node | None) -> None:
        blank = {"subject": "", "sender": "", "recipients": "", "cc": "", "date_utc": "",
                 "is_read": 0, "importance": 1, "attachments": "[]", "body": ""}
        for c in (cmds.children if cmds else []):
            if c.name not in ("Add", "Change", "Delete", "SoftDelete"):
                continue
            sid = c.text("ServerId")
            if not sid:
                raise MailError(f"Sync {c.name} is missing ServerId.")
            if c.name in ("Delete", "SoftDelete"):
                self.db.execute("DELETE FROM messages WHERE folder=? AND sid=?", (fid, sid))
                continue
            d = c.find("ApplicationData")
            if d is None:
                raise MailError(f"Sync {c.name} is missing ApplicationData.")
            try:
                patch = self._message_patch(d)
            except ValueError:
                raise MailError(f"Sync {c.name} contains invalid numeric message data.") from None
            if c.name == "Add":
                self._write_message(fid, sid, {**blank, **patch})
                continue
            row = self.db.execute(
                "SELECT subject, sender, recipients, cc, date_utc, is_read, importance, attachments, body "
                "FROM messages WHERE folder=? AND sid=?", (fid, sid)).fetchone()
            if row is None:
                self._write_message(fid, sid, {**blank, **patch})
                continue
            current = dict(zip(("subject", "sender", "recipients", "cc", "date_utc", "is_read",
                                "importance", "attachments", "body"), row))
            if patch:
                self._write_message(fid, sid, {**current, **patch})

    def fetch_mime(self, fid: str, sid: str) -> bytes:
        root = self.post("ItemOperations", E("ItemOperations:ItemOperations", E("ItemOperations:Fetch",
                         E("ItemOperations:Store", value="Mailbox"), E("AirSync:ServerId", value=sid),
                         E("AirSync:CollectionId", value=fid),
                         E("ItemOperations:Options", E("AirSync:MIMESupport", value="2"),
                           E("AirSyncBase:BodyPreference", E("AirSyncBase:Type", value="4"))))))
        if root is None:
            raise MailError("Empty ItemOperations response.")
        resp = root.find("Response")
        fetched = resp.find("Fetch") if resp is not None else None
        if fetched is None or fetched.text("Status") != "1":
            status = fetched.text("Status") if fetched is not None else root.text("Status")
            raise MailError(f"Message not found on the server (ItemOperations status {status}).")
        props = fetched.find("Properties")
        body = props.find("Body") if props is not None else None
        data = body.find("Data") if body is not None else None
        if data is None or data.value is None:
            raise MailError("The server returned the message without a body.")
        v = data.value
        return v if isinstance(v, bytes) else str(v).encode("utf-8", "surrogateescape")

    def send_mime(self, mime: bytes, save_in_sent: bool = True) -> None:
        """Send a complete RFC 822 message (EAS 14.0 SendMail). Falls back to the 12.1 raw-MIME form."""
        root = E("ComposeMail:SendMail", E("ComposeMail:ClientId", value=secrets.token_hex(8)),
                 E("ComposeMail:SaveInSentItems") if save_in_sent else None, E("ComposeMail:Mime", value=mime))
        try:
            res = self.post("SendMail", root)
        except _HTTPStatus as e:
            if e.command != "SendMail" or e.status != 400:
                raise
            res = self.post("SendMail", raw=mime, content_type="message/rfc822", version="12.1",
                            extra_params={"SaveInSent": "T" if save_in_sent else "F"})
        if res is not None:
            status = res.text("Status")
            if res.tag != "ComposeMail:SendMail" or not status:
                raise MailError("Unexpected SendMail response. Check Sent before retrying.")
            if status != "1":
                raise MailError(f"SendMail rejected by the server, status {status}")

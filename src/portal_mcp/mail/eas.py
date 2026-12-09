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
from urllib.parse import urlparse

import httpx

from .. import __version__
from ..client import ISpaceError, config_dir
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


class MailError(ISpaceError):
    """A mail failure whose message is safe to show (no password)."""


class MailNotConfigured(MailError):
    """No mail account is configured."""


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
        # The CRT can lock byte zero even when the file is empty.
        deadline = time.monotonic() + 60
        while True:
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.1, remaining))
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
        self.host = (host or host_from_env()).rstrip("/")
        parsed = urlparse(self.host)
        if parsed.username or parsed.password:
            raise MailError("Put the password in the keychain or EXMAIL_PASSWORD, not in the server URL.")
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            raise MailError(f"Bad mail server URL: {self.host}")
        if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise MailError("The mail server must use HTTPS. Plain HTTP is allowed only on loopback.")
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
        self.db.executescript(SCHEMA)
        self._harden_db()
        with self._flock():
            self.device_id = self._meta("device_id") or self._meta("device_id", "pm" + secrets.token_hex(8))
            self.policy_key = self._meta("policy_key") or "0"
            self._bind_account()
        if not self.device_id or len(self.device_id) > 32 or not self.device_id.replace("-", "").isalnum():
            raise MailError("Stored device id is unusable; delete the mail config folder and sync again.")
        self.http = httpx.Client(timeout=120, transport=transport, trust_env=parsed.scheme == "https",
                                 headers={"User-Agent": f"portal-mcp/{__version__}"})

    def _bind_account(self) -> None:
        """Caller holds the sync lock. A different address or server must not see the previous mailbox."""
        ident = _account_identity(self.user, self.host)
        stored = self._meta("account")
        if stored and stored != ident:
            self.db.execute("DELETE FROM messages")
            self.db.execute("DELETE FROM folders")
            self.db.execute("DELETE FROM meta WHERE k IN ('folder_key', 'policy_key')")
            self.policy_key = "0"
            self.db.commit()
        if stored != ident:
            self._meta("account", ident)

    @contextlib.contextmanager
    def locked_account_cache(self):
        """Keep the cache bound to this account throughout a reminder snapshot."""
        with self._flock():
            if self._meta("account") != _account_identity(self.user, self.host):
                raise MailError("The mailbox cache now belongs to another account. Reopen the mailbox client.")
            yield

    def _harden_db(self) -> None:
        try:
            os.chmod(self.dir / "cache.sqlite3", 0o600)
        except OSError:
            pass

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
                    fh, self._lock_fh = self._lock_fh, None
                    try:
                        _unlock_file(fh)
                    finally:
                        fh.close()

    def _meta(self, k: str, v: str | None = None, commit: bool = True) -> str | None:
        if v is None:
            r = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
            return r[0] if r else None
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, v))
        if commit:
            self.db.commit()
        return v

    def post(self, cmd: str, root: Node | None = None, raw: bytes | None = None, content_type: str | None = None,
             extra_params: dict | None = None, _retry: bool = True, version: str = EAS_VERSION) -> Node | None:
        params = {"Cmd": cmd, "User": self.user, "DeviceId": self.device_id, "DeviceType": DEVICE_TYPE}
        params.update(extra_params or {})
        headers = {"MS-ASProtocolVersion": version, "X-MS-PolicyKey": self.policy_key,
                   "Content-Type": content_type or "application/vnd.ms-sync.wbxml"}
        body = raw if raw is not None else (encode(root) if root is not None else b"")
        try:
            r = self.http.post(self.host + "/Microsoft-Server-ActiveSync", params=params, content=body,
                               headers=headers, auth=(self.user, self._password))
        except httpx.HTTPError as e:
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
            raise MailError(f"{cmd}: HTTP {r.status_code}")
        try:
            return decode(r.content)
        except (IndexError, ValueError):
            raise MailError(f"{cmd}: incomplete or invalid ActiveSync response.") from None

    def _provision(self) -> None:
        def policy_key(root: Node | None) -> str:
            if root is None or root.tag != "Provision:Provision":
                raise MailError("Provisioning failed: no Provision response.")
            status = root.find("Provision:Status")
            if status is not None and root.text("Provision:Status") != "1":
                raise MailError(f"Provisioning failed: status {root.text('Provision:Status')}.")
            policies = root.find("Provision:Policies")
            policy = policies.find("Provision:Policy") if policies is not None else None
            if policy is None:
                raise MailError("Provisioning failed: the server returned no policy.")
            status = policy.find("Provision:Status")
            if status is not None and policy.text("Provision:Status") != "1":
                raise MailError(f"Provisioning failed: policy status {policy.text('Provision:Status')}.")
            key = policy.text("Provision:PolicyKey", "").strip()
            if not key:
                raise MailError("Provisioning failed: the server returned no policy key.")
            return key

        r1 = self.post("Provision", E("Provision:Provision", E("Provision:Policies", E("Provision:Policy",
                       E("Provision:PolicyType", value="MS-EAS-Provisioning-WBXML")))), _retry=False)
        key = policy_key(r1)
        r2 = self.post("Provision", E("Provision:Provision", E("Provision:Policies", E("Provision:Policy",
                       E("Provision:PolicyType", value="MS-EAS-Provisioning-WBXML"),
                       E("Provision:PolicyKey", value=key), E("Provision:Status", value="1")))), _retry=False)
        key = policy_key(r2)
        with self.db:
            self._meta("policy_key", key, commit=False)
        self.policy_key = key

    def _sync_folders(self) -> None:
        """Caller holds the sync lock."""
        key = self._meta("folder_key") or "0"
        while True:
            root = self.post("FolderSync", E("FolderHierarchy:FolderSync", E("FolderHierarchy:SyncKey", value=key)))
            if root is None:
                raise MailError("FolderSync returned an empty response.")
            status = root.text("Status")
            if status != "9" or key == "0":
                break
            key = "0"  # Keep the stored key until the replacement snapshot succeeds.
        if status != "1":
            raise MailError(f"FolderSync status {status}")
        next_key = root.text("SyncKey", "").strip()
        if not next_key:
            raise MailError("FolderSync returned no SyncKey.")
        ch = root.find("Changes")
        seen = []
        with self.db:
            for n in (ch.children if ch else []):
                sid = n.text("ServerId")
                if n.name in ("Add", "Update") and sid:
                    seen.append(sid)
                    self.db.execute(
                        "INSERT INTO folders(id,parent,name,type) VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                        "parent=excluded.parent, name=excluded.name, type=excluded.type",
                        (sid, n.text("ParentId"), n.text("DisplayName"), int(n.text("Type", "0"))))
                elif n.name == "Delete" and sid:
                    self._drop_folder(sid)
            if key == "0":
                # A zero key is a full snapshot. Removals are not replayed as Delete commands.
                if seen:
                    marks = ",".join("?" * len(seen))
                    stale = self.db.execute(f"SELECT id FROM folders WHERE id NOT IN ({marks})", seen).fetchall()
                else:
                    stale = self.db.execute("SELECT id FROM folders").fetchall()
                for (fid,) in stale:
                    self._drop_folder(fid)
            self._meta("folder_key", next_key, commit=False)

    def _drop_folder(self, fid: str) -> None:
        self.db.execute("DELETE FROM messages WHERE folder=?", (fid,))
        self.db.execute("DELETE FROM folders WHERE id=?", (fid,))

    def folders(self, refresh: bool = False) -> list[dict]:
        with self._flock():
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
        """Return the coverage window only when the latest sync completed."""
        row = self.db.execute("SELECT window FROM folders WHERE id=? AND complete=1", (fid,)).fetchone()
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

    def _page(self, fid: str, filter_type: str) -> tuple[bool, bool]:
        """One Sync round trip. Returns (was_initial_key, more_available). Caller holds the sync lock."""
        key = self.db.execute("SELECT synckey FROM folders WHERE id=?", (fid,)).fetchone()[0]
        root = self.post("Sync", self._sync_request(key, fid, 100, filter_type))
        if root is None:
            if key == "0":
                raise MailError(f"Sync returned an empty response for folder {fid}.")
            return False, False
        colls = root.find("Collections")
        coll = colls.find("Collection") if colls is not None else None
        if coll is None:
            raise MailError(f"Sync failed (status {root.text('Status')})")
        status = coll.text("Status")
        if status in ("3", "8", "12"):  # invalid key / object not found / hierarchy changed
            if status == "12":
                self._sync_folders()
            with self.db:
                self.db.execute("DELETE FROM messages WHERE folder=?", (fid,))
                self.db.execute("UPDATE folders SET synckey='0', complete=0 WHERE id=?", (fid,))
            # Commit the cache reset before asking the caller to retry.
            raise _Restart(status)
        if status != "1":
            raise MailError(f"Sync status {status} for folder {fid}")
        next_key = coll.text("SyncKey", "").strip()
        if not next_key:
            raise MailError(f"Sync returned no SyncKey for folder {fid}.")
        with self.db:
            self._apply(fid, coll.find("Commands"))
            self.db.execute("UPDATE folders SET synckey=? WHERE id=?", (next_key, fid))
        return key == "0", coll.find("MoreAvailable") is not None

    def _run(self, fid: str, filter_type: str, window: str) -> None:
        with self.db:
            self.db.execute("UPDATE folders SET window=?, complete=0 WHERE id=?", (window, fid))
        restarts = 0
        while True:
            try:
                was_initial, more = self._page(fid, filter_type)
            except _Restart as e:
                restarts += 1
                if restarts > 2:
                    raise MailError(f"Sync status {e} for folder {fid}") from None
                continue
            if not more and not was_initial:
                break
        with self.db:
            self.db.execute("UPDATE folders SET complete=1, window=?, synced_at=? WHERE id=?", (window, time.time(), fid))

    def _reset_folder(self, fid: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM messages WHERE folder=?", (fid,))
            self.db.execute("UPDATE folders SET synckey='0', complete=0, window='' WHERE id=?", (fid,))

    def sync_folder(self, fid: str, full: bool = False, max_age: float = 20.0) -> dict:
        """Bring one folder's cache up to date. full=True downloads every message (filter 0).

        A folder already cached in full stays full when full=False, so a later list does not drop history.
        Switching from the 90-day window to full restarts that folder's sync key.
        """
        with self._flock():
            row = self.db.execute(
                "SELECT synckey, complete, synced_at, window FROM folders WHERE id=?", (fid,)).fetchone()
            if row is None:
                raise MailError(f"Unknown folder id {fid}")
            _key, complete, synced_at, window = row
            if full:
                target = WINDOW_ALL
            elif window == WINDOW_ALL:
                target = WINDOW_ALL
            else:
                target = WINDOW_90D
            if window and window != target:
                self._reset_folder(fid)
                complete, synced_at, window = 0, 0, ""
            if complete and window == target and (time.time() - (synced_at or 0)) < max_age:
                return {"window": target, "synced": False}
            self._run(fid, FILTER_ALL if target == WINDOW_ALL else FILTER_90D, target)
            return {"window": target, "synced": True}

    def sync_mailbox(self, full: bool = False, max_age: float = 0.0) -> dict:
        """Sync every mail folder. Inbox and Sent first, Deleted last."""
        folders = self.folders(refresh=True)
        todo = sorted((f for f in folders if f["type"] in MAIL_FOLDER_TYPES),
                      key=lambda f: (f["type"] == 4, f["type"] != 2, f["type"] != 5))
        folders = []
        for f in todo:
            entry = {"id": f["id"], "name": f["name"]}
            try:
                entry["window"] = self.sync_folder(f["id"], full=full, max_age=max_age)["window"]
            except MailError as exc:
                if f["type"] == 2:
                    raise
                entry.update(window=self.window_of(f["id"]), error=str(exc))
            n = self.db.execute("SELECT COUNT(*) FROM messages WHERE folder=?", (f["id"],)).fetchone()[0]
            folders.append(dict(entry, messages=n))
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
            sid = c.text("ServerId")
            if not sid:
                continue
            if c.name in ("Delete", "SoftDelete"):
                self.db.execute("DELETE FROM messages WHERE folder=? AND sid=?", (fid, sid))
                continue
            d = c.find("ApplicationData")
            if d is None or c.name not in ("Add", "Change"):
                continue
            patch = self._message_patch(d)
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
        except MailError as e:
            if "HTTP 400" not in str(e):
                raise
            res = self.post("SendMail", raw=mime, content_type="message/rfc822", version="12.1",
                            extra_params={"SaveInSent": "T" if save_in_sent else "F"})
        if res is not None:
            if res.tag != "ComposeMail:SendMail":
                raise MailError(f"SendMail returned an unexpected response ({res.tag}).")
            status = res.text("ComposeMail:Status")
            if status != "1":
                raise MailError(f"SendMail rejected by the server, status {status or 'missing'}")

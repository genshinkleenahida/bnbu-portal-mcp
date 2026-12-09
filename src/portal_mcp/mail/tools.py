"""School-mail tools. Registered on the same MCP server as the iSpace tools, under the mail_ prefix.

Times are UTC+8, matching the rest of portal-mcp. Search reads the local cache because this server
has no ActiveSync Search command.
"""
import email
import email.policy
import json
import mimetypes
import os
import re
import secrets
import threading
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, formatdate, getaddresses, make_msgid, parseaddr
from pathlib import Path
from typing import NamedTuple

from ..client import fmt_time
from .eas import (
    WINDOW_ALL,
    Eas,
    MailError,
    MailNotConfigured,
    _account_identity,
    get_credentials,
)

UTC8 = timezone(timedelta(hours=8))
_client: Eas | None = None


class _SendPreview(NamedTuple):
    account: str
    key: dict[str, str | tuple[str, ...]]
    preview: dict
    mime: bytes
    expires_at: float


_previews: dict[str, _SendPreview] = {}
_preview_lock = threading.Lock()
_PREVIEW_TTL = 600
_MAX_PREVIEWS = 32


def reset_client() -> None:
    global _client
    _client = None


def set_client(c: Eas | None) -> None:
    global _client
    _client = c


def mail_configured() -> bool:
    if _client is not None:
        return True
    try:
        get_credentials()
        return True
    except MailNotConfigured:
        return False


def client() -> Eas:
    global _client
    if _client is None:
        user, pw = get_credentials()
        _client = Eas(user, pw)
    return _client


def parse_utc(s: str) -> datetime | None:
    try:
        return datetime.fromisoformat((s or "").replace("Z", "+00:00")).astimezone(timezone.utc)
    except (ValueError, AttributeError, TypeError):
        return None


def fmt_mail_time(s: str) -> str:
    d = parse_utc(s)
    return fmt_time(d.timestamp()) if d else (s or "")


def parse_since(since: str | None) -> str | None:
    """'2026-12-01', '2026-12-01 08:00' (UTC+8), or relative '3d' / '12h' / '2w'. Returns a UTC ISO stamp."""
    if not since or not str(since).strip():
        return None
    s = str(since).strip()
    m = re.fullmatch(r"(\d+)\s*([dhw])", s, re.I)
    if m:
        n, unit = int(m.group(1)), {"d": "days", "h": "hours", "w": "weeks"}[m.group(2).lower()]
        d = datetime.now(timezone.utc) - timedelta(**{unit: n})
    else:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            raise MailError(f"Cannot parse since={since!r}. Use '2026-12-01', '2026-12-01 08:00', or '3d'.") from None
        if d.tzinfo is None:
            d = d.replace(tzinfo=UTC8)
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def sender_matches(sender: str, filt: str) -> bool:
    """Empty filter matches everyone. '@bnbu.edu.cn' matches that exact domain. Anything else is a case-insensitive substring."""
    filt = (filt or "").strip().lower()
    if not filt:
        return True
    if filt.startswith("*"):
        filt = filt[1:].lstrip()
    if filt.startswith("@"):
        domain = filt[1:]
        return any(addr.rsplit("@", 1)[-1].lower() == domain for _, addr in getaddresses([sender or ""]) if "@" in addr)
    return filt in (sender or "").lower()


def html_to_text(h: str) -> str:
    from html.parser import HTMLParser

    class _Text(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.out: list[str] = []
            self.skip = 0

        def handle_starttag(self, tag, attrs):
            if tag in ("script", "style"):
                self.skip += 1
            elif tag in ("br", "p", "div", "tr", "li", "h1", "h2", "h3", "table"):
                self.out.append("\n")

        def handle_endtag(self, tag):
            if tag in ("script", "style"):
                self.skip = max(0, self.skip - 1)
            elif tag in ("p", "div", "tr", "li"):
                self.out.append("\n")

        def handle_data(self, data):
            if not self.skip:
                self.out.append(data)

    p = _Text()
    p.feed(h or "")
    return re.sub(r"\n\s*\n\s*\n+", "\n\n", re.sub(r"[ \t\r\f\v]+", " ", "".join(p.out))).strip()


def parse_mime(raw: bytes) -> EmailMessage:
    return email.message_from_bytes(raw, policy=email.policy.default)


def plain_body(msg: EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain",))
    if part is not None:
        try:
            return part.get_content().strip()
        except (LookupError, ValueError):
            pass
    part = msg.get_body(preferencelist=("html",))
    if part is not None:
        try:
            return html_to_text(part.get_content())
        except (LookupError, ValueError):
            pass
    return ""


def attachment_bytes(part) -> bytes:
    """Bytes to save. An attached message is the enclosed mail, not the MIME wrapper around it."""
    if part.get_content_type() == "message/rfc822":
        payload = part.get_payload()
        if isinstance(payload, list) and payload and hasattr(payload[0], "as_bytes"):
            return payload[0].as_bytes()
        raw = part.get_payload(decode=True)
        return raw or b""
    return part.get_payload(decode=True) or b""


def attachments_of(msg: EmailMessage) -> list[dict]:
    out = []
    for i, p in enumerate(msg.iter_attachments()):
        if p.get_content_type() == "message/rfc822":
            inner = p.get_payload(0) if isinstance(p.get_payload(), list) else None
            name = p.get_filename() or ((inner["Subject"] if inner is not None else None) or "message") + ".eml"
        else:
            name = p.get_filename() or f"attachment-{i + 1}{mimetypes.guess_extension(p.get_content_type()) or ''}"
        data = attachment_bytes(p)
        out.append({"name": name, "content_type": p.get_content_type(), "size": len(data), "_part": p})
    for p in msg.walk():
        if p.get_content_disposition() == "inline" and p.get_filename() and not any(p is a["_part"] for a in out):
            data = p.get_payload(decode=True) or b""
            out.append({"name": p.get_filename(), "content_type": p.get_content_type(), "size": len(data),
                        "_part": p, "inline": True})
    return out


def split_id(mid: str) -> tuple[str, str]:
    if not mid or ":" not in mid:
        raise MailError("Invalid id. Use the id from mail_list or mail_search (format 'folder:server_id').")
    folder, sid = mid.split(":", 1)
    if not folder or not sid:
        raise MailError("Invalid id. Use the id from mail_list or mail_search (format 'folder:server_id').")
    return folder, sid


def safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name or "").strip(" .")
    if cleaned in ("", ".", ".."):
        return "attachment"
    return cleaned


def _coverage(windows: set[str]) -> str:
    if windows and windows <= {WINDOW_ALL}:
        return "complete"
    return ("about 90 days (ActiveSync's 3-month filter; the protocol has no exact 90-day value). "
            "mail_sync with full=true downloads the whole mailbox into the cache")


def _row(r, names: dict[str, str], snippet: str | None = None) -> dict:
    fid, sid, subject, sender, to, cc, date, is_read, _imp, atts, body = r
    d = {"id": f"{fid}:{sid}", "folder": names.get(fid, fid), "date": fmt_mail_time(date), "from": sender,
         "to": (to or "").rstrip(", "), "subject": subject or "", "unread": not is_read,
         "attachments": [a.get("name") for a in json.loads(atts or "[]") if a.get("name")]}
    if cc:
        d["cc"] = cc.rstrip(", ")
    text = snippet if snippet is not None else re.sub(r"\s+", " ", body or "").strip()[:160]
    if text:
        d["snippet"] = text
    return d


def _snippet_around(body: str, terms: list[str]) -> str:
    flat = re.sub(r"\s+", " ", body or "")
    low = flat.lower()
    for t in terms:
        i = low.find(t.lower())
        if i >= 0:
            return ("…" if i > 60 else "") + flat[max(0, i - 60): i + 100] + "…"
    return flat[:160]


def _header_date(msg: EmailMessage) -> str:
    try:
        value = msg["Date"]
        dt = getattr(value, "datetime", None)
        if dt is not None:
            text = fmt_time(dt.timestamp())
            if text:
                return text
    except (TypeError, ValueError, OverflowError, AttributeError):
        pass
    return str(msg["Date"] or "")


# ---- tools --------------------------------------------------------------------------------------
def mail_list_folders(refresh: bool = False) -> dict:
    """List mailbox folders (id, name, kind, cached message count). refresh=true re-reads the tree from the server.

    Mail folders (Inbox, Sent, Drafts, Deleted, and custom ones) work with the other mail tools.
    Calendar, contacts and tasks folders are listed but not readable here."""
    c = client()
    names = {1: "generic", 2: "inbox", 3: "drafts", 4: "deleted", 5: "sent", 6: "outbox", 8: "calendar",
             9: "contacts", 15: "tasks", 12: "mail"}
    out = []
    for f in c.folders(refresh):
        n = c.db.execute("SELECT COUNT(*) FROM messages WHERE folder=?", (f["id"],)).fetchone()[0]
        out.append({"id": f["id"], "name": f["name"], "kind": names.get(f["type"], f"type{f['type']}"),
                    "readable": f["type"] in (1, 2, 3, 4, 5, 6, 12), "cached_messages": n,
                    "window": c.window_of(f["id"]) or None})
    return {"folders": out}


def mail_list(folder: str = "Inbox", limit: int = 20, since: str = "", unread_only: bool = False) -> dict:
    """Newest messages in one folder (default Inbox), with sender, subject, time (UTC+8), unread flag and a snippet.

    Syncs that folder first. The default cache window is about 90 days; a folder already fully synced stays complete.
    folder is a name (Inbox, Sent, Drafts, Deleted, ...), an alias, or an id. since is '2026-12-01',
    '2026-12-01 08:00' (UTC+8), or '3d' / '12h' / '2w'. Use mail_read with the returned id for the full text."""
    c = client()
    f = c.resolve_folder(folder)
    c.sync_folder(f["id"])
    q, args = "SELECT * FROM messages WHERE folder=?", [f["id"]]
    s = parse_since(since)
    if s:
        q += " AND date_utc >= ?"
        args.append(s)
    if unread_only:
        q += " AND is_read=0"
    q += " ORDER BY date_utc DESC LIMIT ?"
    args.append(max(1, min(int(limit), 200)))
    rows = c.db.execute(q, args).fetchall()
    return {"emails": [_row(r, {f["id"]: f["name"]}) for r in rows], "folder": f["name"],
            "coverage": _coverage({c.window_of(f["id"])})}


def mail_search(query: str, folder: str = "all", limit: int = 20, since: str = "") -> dict:
    """Search cached mail, newest first. Every word must appear (case-insensitive); quote a phrase with double quotes.

    Matches sender, recipients, subject, or the first 20,000 characters of the body. folder is a name, an id, or
    'all' (every mail folder except Deleted). The server has no Search command, so this only sees the local cache,
    which is updated first. coverage says whether that is about 90 days or the whole folder."""
    c = client()
    terms = [a or b for a, b in re.findall(r'"([^"]+)"|(\S+)', query or "")]
    if not terms:
        raise MailError("Empty query.")
    if folder.strip().lower() == "all":
        folders = [f for f in c.mail_folders() if f["type"] != 4]
    else:
        folders = [c.resolve_folder(folder)]
    if not folders:
        return {"emails": [], "coverage": _coverage(set()), "query": query}
    names = {f["id"]: f["name"] for f in folders}
    for f in folders:
        c.sync_folder(f["id"])
    marks = ",".join("?" * len(folders))
    q, args = f"SELECT * FROM messages WHERE folder IN ({marks})", [f["id"] for f in folders]
    s = parse_since(since)
    if s:
        q += " AND date_utc >= ?"
        args.append(s)
    for t in terms:
        like = "%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        q += (" AND (subject LIKE ? ESCAPE '\\' OR sender LIKE ? ESCAPE '\\' OR recipients LIKE ? ESCAPE '\\' "
              "OR cc LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\')")
        args += [like] * 5
    q += " ORDER BY date_utc DESC LIMIT ?"
    args.append(max(1, min(int(limit), 100)))
    rows = c.db.execute(q, args).fetchall()
    return {"emails": [_row(r, names, _snippet_around(r[10], terms)) for r in rows], "query": query,
            "coverage": _coverage({c.window_of(f["id"]) for f in folders})}


def mail_read(id: str, max_chars: int = 30000) -> dict:
    """Read one message by id (from mail_list or mail_search): headers, plain-text body, and attachment names.

    HTML bodies are converted to text. Use mail_download_attachment to save a file. Nothing is marked read."""
    c = client()
    fid, sid = split_id(id)
    msg = parse_mime(c.fetch_mime(fid, sid))
    body = plain_body(msg)
    res = {"id": id, "subject": str(msg["Subject"] or ""), "from": str(msg["From"] or ""), "to": str(msg["To"] or ""),
           "cc": str(msg["Cc"] or ""), "reply_to": str(msg["Reply-To"] or ""), "date": _header_date(msg),
           "message_id": str(msg["Message-ID"] or ""),
           "attachments": [{k: v for k, v in a.items() if k != "_part"} for a in attachments_of(msg)],
           "body": body[: max(0, int(max_chars))]}
    if len(body) > int(max_chars):
        res["body_truncated"] = True
    return {k: v for k, v in res.items() if v not in ("", None, []) or k == "body"}


def _open_windows_exclusive(path: str, flags: int) -> int:
    """Create a file exclusively without following a reparse point at its name."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel.CreateFileW
    create_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create_file.restype = wintypes.HANDLE
    generic_write, create_new, open_reparse_point = 0x40000000, 1, 0x00200000
    handle = create_file(path, generic_write, 0, None, create_new, open_reparse_point, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return msvcrt.open_osfhandle(handle, flags & os.O_BINARY)
    except BaseException:
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle(handle)
        Path(path).unlink(missing_ok=True)
        raise


def mail_download_attachment(id: str, name: str, dest_dir: str = "") -> dict:
    """Save one attachment of a message. name is the file name from mail_read (case-insensitive; a unique substring works).

    dest_dir defaults to ~/Downloads/portal-mcp-mail. Returns the saved path and size. Existing files are not overwritten."""
    c = client()
    fid, sid = split_id(id)
    msg = parse_mime(c.fetch_mime(fid, sid))
    atts = attachments_of(msg)
    hit = [a for a in atts if a["name"].lower() == name.lower()] or [a for a in atts if name.lower() in a["name"].lower()]
    if len(hit) != 1:
        which = "no" if not hit else "multiple"
        raise MailError(f"{which} attachment matches {name!r}. Available: {[a['name'] for a in atts]}")
    a = hit[0]
    part = a["_part"]
    data = attachment_bytes(part)
    dest = Path(dest_dir).expanduser() if dest_dir else Path.home() / "Downloads" / "portal-mcp-mail"
    dest.mkdir(parents=True, exist_ok=True)
    safe = safe_filename(a["name"])
    path, n = dest / safe, 1
    # On Windows, the CRT's exclusive mode can follow a dangling symlink.
    opener = _open_windows_exclusive if os.name == "nt" else None
    while True:
        try:
            fh = open(path, "xb", opener=opener)
            break
        except FileExistsError:
            path = dest / f"{Path(safe).stem} ({n}){Path(safe).suffix}"
            n += 1
    try:
        with fh:
            fh.write(data)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return {"saved_to": str(path.resolve()), "bytes": len(data), "content_type": a["content_type"]}


def build_message(sender: str, to: list[str], cc: list[str], bcc: list[str], subject: str, body: str,
                  attachments: list[str] | None = None, in_reply_to: str | None = None,
                  references: str | None = None) -> EmailMessage:
    if any(c in sender for c in "\r\n"):
        raise MailError("The mailbox address cannot contain a line break.")
    if any(c in (subject or "") for c in "\r\n"):
        raise MailError("Subject must be a single line.")
    m = EmailMessage(policy=email.policy.SMTP)
    m["From"] = sender
    m["To"] = ", ".join(to)
    if cc:
        m["Cc"] = ", ".join(cc)
    if bcc:
        m["Bcc"] = ", ".join(bcc)
    m["Subject"] = subject
    m["Date"] = formatdate(localtime=False)
    domain = sender.split("@")[-1] if "@" in sender else "localhost"
    m["Message-ID"] = make_msgid(domain=domain)
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
        m["References"] = (references + " " if references else "") + in_reply_to
    m.set_content(body)
    for p in attachments or []:
        path = Path(p).expanduser()
        if not path.is_file():
            raise MailError(f"Attachment not found: {p}")
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        maintype, _, subtype = ctype.partition("/")
        m.add_attachment(path.read_bytes(), maintype=maintype, subtype=subtype or "octet-stream", filename=path.name)
    return m


def _addrs(v) -> list[str]:
    if v is None or v == "" or v == []:
        return []
    items = [v] if isinstance(v, str) else list(v)
    out = []
    for it in items:
        if any(c in str(it) for c in "\r\n"):
            raise MailError("Invalid email address.")
        for name, addr in getaddresses([str(it).replace(";", ",")]):
            if any(c in f"{name}{addr}" for c in "\r\n"):
                raise MailError("Invalid email address.")
            if addr:
                out.append(formataddr((name, addr)))
    if not out and any(str(it).strip() for it in items):
        raise MailError("Invalid email address.")
    for o in out:
        addr = parseaddr(o)[1]
        if "@" not in addr or addr.startswith("@") or addr.endswith("@") or " " in addr:
            raise MailError(f"Invalid email address: {o}")
    return out


def _confirmed(confirm) -> bool:
    """Only a real confirmation sends. The string "false" must not count as true."""
    if isinstance(confirm, str):
        return confirm.strip().lower() == "true"
    return confirm is True


def _discard_expired_previews(now: float) -> None:
    for token, snapshot in list(_previews.items()):
        if snapshot.expires_at <= now:
            del _previews[token]


def mail_send(to: list[str] | str | None = None, subject: str | None = None, body: str | None = None,
              cc: list[str] | str | None = None, bcc: list[str] | str | None = None, reply_to_id: str | None = None,
              attachments: list[str] | None = None, confirm: bool = False, preview_id: str = "") -> dict:
    """Prepare a message and send it only when confirm=true, after the user has approved the preview.

    AI clients must show the returned preview (recipients, subject, body, attachments, threading) to the user
    and call mail_send again with preview_id and confirm=true only after the user explicitly approves.
    Without confirm=true nothing is sent.

    Plain text, from the logged-in mailbox, with a copy saved in Sent. to, cc and bcc are addresses (a list or a
    comma-separated string). reply_to_id (from mail_list or mail_search) threads the reply: In-Reply-To, References,
    a Re: subject, and the original text quoted under the body; if to is empty the reply goes to the original sender.
    attachments are local file paths."""
    c = client()
    account = _account_identity(c.user, c.host)
    confirmed = _confirmed(confirm)
    snapshot = None
    if confirmed and preview_id:
        with _preview_lock:
            _discard_expired_previews(time.monotonic())
            snapshot = _previews.pop(preview_id, None)
        if snapshot is None:
            raise MailError("Mail preview is unknown, expired, or already used. Request a new preview.")
        if snapshot.account != account:
            raise MailError("This mail preview belongs to a different mailbox.")

    given = {"to": None if to is None else tuple(_addrs(to)),
             "cc": None if cc is None else tuple(_addrs(cc)),
             "bcc": None if bcc is None else tuple(_addrs(bcc)),
             "subject": subject, "body": body, "reply_to_id": reply_to_id,
             "attachments": None if attachments is None else
             tuple(str(Path(p).expanduser().absolute()) for p in attachments)}
    key = {"to": (), "cc": (), "bcc": (), "subject": "", "body": "", "reply_to_id": "", "attachments": ()}
    key.update({name: value for name, value in given.items() if value is not None})
    if snapshot is not None:
        # A reply preview can fill in a recipient, subject and quoted body.
        rendered = {"to": tuple(snapshot.preview["to"]), "subject": snapshot.preview["subject"],
                    "body": snapshot.preview["body"]}
        for name, value in given.items():
            if value is not None and value != snapshot.key[name] and value != rendered.get(name):
                raise MailError(f"The {name} differs from the approved mail preview. Request a new preview.")
    elif confirmed:
        with _preview_lock:
            _discard_expired_previews(time.monotonic())
            for token in reversed(_previews):
                candidate = _previews[token]
                if candidate.account == account and candidate.key == key:
                    snapshot = _previews.pop(token)
                    break
    if snapshot is not None:
        c.send_mime(snapshot.mime)
        return {"sent": True, "preview": snapshot.preview, "note": "Sent."}

    to_l, cc_l, bcc_l = list(key["to"]), list(key["cc"]), list(key["bcc"])
    subject, body = key["subject"], key["body"]
    irt = refs = None
    if reply_to_id:
        fid, sid = split_id(reply_to_id)
        orig = parse_mime(c.fetch_mime(fid, sid))
        irt = str(orig["Message-ID"] or "").strip() or None
        refs = " ".join(str(orig["References"] or "").split()) or None
        if not to_l:
            to_l = _addrs(str(orig["Reply-To"] or orig["From"] or ""))
        if not re.match(r"(?i)\s*(re|回复|答复)\s*[:：]", subject or ""):
            subject = "Re: " + (subject or str(orig["Subject"] or ""))
        when = ""
        try:
            dt = getattr(orig["Date"], "datetime", None)
            if dt is not None:
                when = dt.astimezone(UTC8).strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError, OverflowError, AttributeError):
            when = ""
        quoted = "\n".join("> " + ln for ln in plain_body(orig).splitlines()[:200])
        body = f"{body}\n\nOn {when} (UTC+8), {orig['From']} wrote:\n{quoted}\n"
    if not to_l:
        raise MailError("No recipients.")
    msg = build_message(c.user, to_l, cc_l, bcc_l, subject, body, list(key["attachments"]), irt, refs)
    mime = msg.as_bytes()
    files = [{"name": a["name"], "bytes": a["size"]} for a in attachments_of(msg)]
    preview = {"from": c.user, "to": to_l, "cc": cc_l, "bcc": bcc_l, "subject": subject, "body": body,
               "attachments": files, "threading": {"in_reply_to": str(msg["In-Reply-To"] or ""),
                                                   "references": str(msg["References"] or "")},
               "save_in_sent": True, "mime_bytes": len(mime)}
    if reply_to_id:
        preview["reply_to_id"] = reply_to_id
    if not confirmed:
        token = secrets.token_urlsafe(24)
        with _preview_lock:
            now = time.monotonic()
            _discard_expired_previews(now)
            if len(_previews) >= _MAX_PREVIEWS:
                del _previews[next(iter(_previews))]
            _previews[token] = _SendPreview(account, key, deepcopy(preview), mime, now + _PREVIEW_TTL)
        return {"sent": False, "confirm_required": True, "preview_id": token, "preview": preview,
                "note": "Not sent. Show this preview to the user. Send only after they approve, by calling "
                        "mail_send with preview_id and confirm=true."}
    c.send_mime(mime)
    return {"sent": True, "preview": preview, "note": "Sent."}


def _cli_mail_send(to: list[str] | str | None = None, subject: str = "", body: str = "",
                   cc: list[str] | str | None = None, bcc: list[str] | str | None = None, reply_to_id: str = "",
                   attachments: list[str] | None = None, confirm: bool = False) -> dict:
    """Prepare a message and send it after reviewing the preview and passing --confirm."""
    # The CLI derives flag types from these defaults and runs in a separate process.
    return mail_send(to, subject, body, cc, bcc, reply_to_id, attachments, confirm)


def mail_sync(full: bool = False) -> dict:
    """Download mail into the local cache. The default window is about 90 days; full=true downloads every message.

    Search and list only see cached mail. full=true restarts each folder that was previously limited to 90 days
    and downloads its whole history. This can take a while and stores message text on this computer."""
    c = client()
    result = c.sync_mailbox(full=full, max_age=0)
    folders = result["folders"]
    result["coverage"] = ("partial (some folders failed to sync)" if any("error" in f for f in folders)
                          else _coverage({f["window"] for f in folders}))
    return result


def inbox_for_notices(c: Eas | None = None) -> list[dict]:
    """Sync Inbox (default window) and return messages shaped like other notices. Raises MailError."""
    c = c if c is not None else client()
    out = []
    with c.locked_account_cache():
        folder = c.resolve_folder("Inbox")
        c.sync_folder(folder["id"])
        rows = c.db.execute(
            "SELECT sid, subject, sender, date_utc, body FROM messages WHERE folder=? ORDER BY date_utc DESC",
            (folder["id"],))
        for sid, subject, sender, date_utc, body in rows:
            d = parse_utc(date_utc)
            ts = d.timestamp() if d else 0
            out.append({"key": f"mail:{folder['id']}:{sid}", "source": "mail", "course": None,
                        "title": subject or "(no subject)", "date": fmt_mail_time(date_utc), "ts": ts,
                        "text": re.sub(r"\s+", " ", body or "").strip()[:300], "from": sender or ""})
    return out


TOOLS = [mail_list_folders, mail_list, mail_search, mail_read, mail_download_attachment, mail_send, mail_sync]
COMMANDS = [(mail_sync, "sync"), (mail_list_folders, "folders"), (mail_list, "list"), (mail_search, "search"),
            (mail_read, "read"), (mail_download_attachment, "download"), (_cli_mail_send, "send")]

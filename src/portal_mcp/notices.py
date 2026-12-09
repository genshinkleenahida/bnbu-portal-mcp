"""Account-scoped iSpace, Inbox and assignment reminders, and desktop notification delivery."""
import os
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from . import notice_state
from .client import ISpace, ISpaceError
from .mail import tools as mail
from .mail.eas import MailError, MailNotConfigured, account_key
from .textinfo import notice_source

FIRST_RUN_DAYS = 7
_TOAST = ("[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime]"
          "|Out-Null;$t=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(1);"
          "$n=$t.GetElementsByTagName('text');$n.Item(0).AppendChild($t.CreateTextNode($env:T))|Out-Null;"
          "$n.Item(1).AppendChild($t.CreateTextNode($env:B))|Out-Null;[Windows.UI.Notifications."
          "ToastNotificationManager]::CreateToastNotifier('portal-mcp').Show([Windows.UI.Notifications.ToastNotification]::new($t))")


def _ispace_scope(c: ISpace) -> str:
    return f"ispace:{c.site_url}:{c.userid()}"


def _stable_read(c, read):
    # A request can renew an expired token. Discard the whole mixed snapshot before writing anything.
    for _ in range(2):
        scope = _ispace_scope(c)
        generation = c.session_generation
        data = read(scope)
        if _ispace_scope(c) == scope and c.session_generation == generation:
            return scope, data
    raise ISpaceError("iSpace login changed during collection. Retry the check.")


def _new_notices(c: ISpace, mark_seen: bool = True, now: float = 0, mail_from: str = "", *,
                 desktop: bool = False) -> tuple[dict, list[str]]:
    now = now or time.time()
    fresh, scopes, sources = [], [], {}
    first_checks = []

    def read_ispace(scope):
        snapshots = {}
        for source in ("announcement", "label", "page", "notification", "message"):
            since = now - FIRST_RUN_DAYS * 86400
            if source in ("notification", "message"):
                checkpoint = notice_state.scan_since(scope, source)
                if checkpoint is not None:
                    since = checkpoint
            items, errors = notice_source(c, source, int(since))
            # Use observed server timestamps. A fast local clock must not skip later arrivals.
            boundary = None
            if source in ("notification", "message"):
                boundary = max((item["ts"] for item in items), default=int(since))
                boundary = min(boundary, int(now))
            snapshots[source] = items, errors, boundary
        return snapshots

    def read_mail():
        mailbox = mail.client()
        scope = "mail:" + account_key(mailbox.user, mailbox.host)
        return scope, mail.inbox_for_notices(mailbox)

    with ThreadPoolExecutor(max_workers=2) as pool:
        ispace_read = pool.submit(_stable_read, c, read_ispace)
        mail_read = pool.submit(read_mail)
        try:
            scope, snapshots = ispace_read.result()
            if any(items or not errors for items, errors, _ in snapshots.values()):
                scopes.append(scope)
            for source, (items, errors, boundary) in snapshots.items():
                if errors:
                    sources[source] = {"status": "partial" if items else "error", "error": "; ".join(errors)}
                    if not items:
                        continue
                else:
                    sources[source] = {"status": "ok"}
                try:
                    first, claimed = notice_state.process(
                        scope, source, items, now, mark_seen=mark_seen, complete=not errors, desktop=desktop,
                        first_days=FIRST_RUN_DAYS, checkpoint=boundary)
                except (OSError, sqlite3.Error) as exc:
                    sources[source] = {"status": "error", "error": f"Could not record reminder state: {exc}"}
                    continue
                fresh.extend(claimed)
                first_checks.append(first)
                sources[source]["first_run"] = first
        except (ISpaceError, OSError, sqlite3.Error) as exc:
            sources["ispace"] = {"status": "error", "error": str(exc)}

        try:
            scope, items = mail_read.result()
            scopes.append(scope)
            first, claimed = notice_state.process(
                scope, "mail", items, now, mark_seen=mark_seen, desktop=desktop, first_days=FIRST_RUN_DAYS,
                fixed_baseline=True, eligible=lambda item: mail.sender_matches(item.get("from") or "", mail_from))
            sources["mail"] = {"status": "ok", "first_run": first}
            if not first_checks:
                first_checks.append(first)
            fresh.extend(claimed)
        except MailNotConfigured:
            sources["mail"] = {"status": "unconfigured"}
        except (MailError, OSError, sqlite3.Error) as exc:
            sources["mail"] = {"status": "error", "error": str(exc)}

    result = {"first_run": bool(first_checks) and all(first_checks),
              "notices": sorted(fresh, key=lambda item: item["ts"], reverse=True), "sources": sources}
    if "error" in sources["mail"]:
        result["mail_error"] = sources["mail"]["error"]
    return result, scopes


def new_notices(c: ISpace, mark_seen: bool = True, now: float = 0, mail_from: str = "") -> dict:
    """Return unseen notices and each source's collection status. A preview leaves reminder state untouched."""
    result, _ = _new_notices(c, mark_seen, now, mail_from)
    return result


def diagnostics(result: dict):
    for name, source in result["sources"].items():
        if "error" in source:
            yield f"{name}: {source['error']}"


def mark_notices_seen(c: ISpace) -> dict:
    result = new_notices(c)
    return {"ok": all(source["status"] in ("ok", "unconfigured") for source in result["sources"].values()),
            "sources": result["sources"]}


def _due_soon(c: ISpace, hours: float, now: float = 0, *, desktop: bool = False) -> tuple[list[dict], list[str]]:
    now = now or time.time()
    scope, rows = _stable_read(c, lambda _: c.upcoming_deadlines(hours / 24 + 1))
    items = [dict(row, key=f"{row['assignid']}:{row['due_ts']}") for row in rows
             if 0 <= row["due_ts"] - now <= hours * 3600]
    _, fresh = notice_state.process(scope, "due", items, now, first_days=None, desktop=desktop)
    return [{k: v for k, v in row.items() if k != "key"} for row in fresh], [scope]


def due_soon(c: ISpace, hours: float, now: float = 0) -> list[dict]:
    """Assignments due within `hours` that have not been reported for this account and deadline."""
    fresh, _ = _due_soon(c, hours, now)
    return fresh


def notify(title: str, body: str) -> bool:
    """Desktop notification: PowerShell toast (Windows), osascript (macOS), notify-send (Linux). False if unavailable."""
    title, body = title.replace("\x00", ""), body.replace("\x00", "")
    env = None
    if sys.platform == "win32":
        cmd, env = ["powershell", "-NoProfile", "-Command", "$ErrorActionPreference='Stop';" + _TOAST], {
            **os.environ, "T": title, "B": body}
    elif sys.platform == "darwin":
        cmd = ["osascript", "-e", "on run argv", "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
               "-e", "end run", "--", title, body]
    else:
        cmd = ["notify-send", "--", title, body]
    try:
        return subprocess.run(cmd, env=env, capture_output=True, timeout=15).returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _deliver_pending(scopes, push, report):
    now = time.time()
    batch = notice_state.claim_pending(scopes, now=now)
    if not batch:
        return
    ids = [row_id for row_id, _ in batch]
    claimed_until = now + notice_state.OUTBOX_LEASE_SECONDS
    body = f"{len(batch)} new: " + "; ".join(title for _, title in batch[:3])
    try:
        accepted = push("iSpace", body)
    except Exception as e:
        notice_state.release(ids, claimed_until=claimed_until)
        report(f"desktop: notification failed ({type(e).__name__}); will retry")
        return
    if accepted is False:
        notice_state.release(ids, claimed_until=claimed_until)
        report("desktop: notification failed; will retry")
        return
    notice_state.ack(ids, claimed_until=claimed_until)


def watch(c: ISpace, interval: float = 30.0, deadlines: float = 0.0, once: bool = False,
          out=print, sleep=time.sleep, push=notify, mail_from: str = "") -> list[str]:
    """Print newly claimed items and retry outstanding desktop notifications for the active accounts."""
    def report(message: str):
        if out is print:
            print(message, file=sys.stderr)
        else:
            out(message)

    while True:
        items, due, scopes = [], [], []
        try:
            result, scopes = _new_notices(c, mail_from=mail_from, desktop=True)
            items = result["notices"]
            for message in diagnostics(result):
                report(message)
        except (ISpaceError, OSError, sqlite3.Error) as e:
            report(f"notices: {e}")
        if deadlines:
            try:
                due, due_scopes = _due_soon(c, deadlines, desktop=True)
            except (ISpaceError, OSError, sqlite3.Error) as e:
                report(f"deadlines: {e}")
                due_scopes = []
                if any(scope.startswith("ispace:") for scope in scopes):
                    try:
                        current = _ispace_scope(c)
                        due_scopes = [current] if current in scopes else []
                    except ISpaceError:
                        pass
            # An expired session may have reauthenticated as a different user while checking deadlines.
            if any(scope.startswith("ispace:") and scope not in due_scopes for scope in scopes):
                items = [item for item in items if item["source"] == "mail"]
            scopes = [scope for scope in scopes if not scope.startswith("ispace:")] + due_scopes

        lines = []
        for n in items:
            group = n.get("from") if n["source"] == "mail" else n.get("course")
            lines.append(f"{n.get('date') or '(no date)'} {n['source']} [{group or ''}]: {n['title']}")
        for r in due:
            lines.append(f"DUE {r['due']} ({r['in']}): {r['course']} / {r['name']}")
        for ln in lines:
            out(ln)
        try:
            _deliver_pending(scopes, push, report)
        except (OSError, sqlite3.Error) as e:
            report(f"desktop: could not access pending notifications: {e}")
        if once:
            return lines
        sleep(max(interval, 1) * 60)

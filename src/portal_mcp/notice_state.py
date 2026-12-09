"""Per-account reminder claims, scan checkpoints and pending desktop notifications."""
import os
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager

from .client import config_dir


_DAY = 86400
_KEEP_DAYS = 120
OUTBOX_LEASE_SECONDS = 60.0


@contextmanager
def _transaction(write: bool) -> Iterator[sqlite3.Connection | None]:
    path = config_dir() / "notice_state.sqlite3"
    if write:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # SQLite derives the journal permissions from the database. Set them at creation.
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    elif not path.exists():
        yield None
        return

    uri = path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sources'").fetchone():
            if not write:
                yield None
                return
            db.execute("CREATE TABLE sources (scope TEXT NOT NULL, source TEXT NOT NULL, baseline REAL, "
                       "checkpoint REAL, initialized INTEGER NOT NULL, PRIMARY KEY (scope, source))")
            db.execute("CREATE TABLE seen (scope TEXT NOT NULL, source TEXT NOT NULL, item_key TEXT NOT NULL, "
                       "last_visible REAL NOT NULL, PRIMARY KEY (scope, source, item_key))")
            db.execute("CREATE TABLE outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, "
                       "source TEXT NOT NULL, item_key TEXT NOT NULL, title TEXT NOT NULL, "
                       "claimed_until REAL NOT NULL DEFAULT 0, "
                       "UNIQUE (scope, source, item_key))")
        elif write and not any(row[1] == "claimed_until" for row in db.execute("PRAGMA table_info(outbox)")):
            db.execute("ALTER TABLE outbox ADD COLUMN claimed_until REAL NOT NULL DEFAULT 0")
        yield db


def scan_since(scope: str, source: str) -> float | None:
    """Resume at the last complete boundary, or the original start of an incomplete first scan."""
    with _transaction(False) as db:
        if db is None:
            return None
        row = db.execute("SELECT coalesce(checkpoint, baseline) FROM sources WHERE scope=? AND source=?", (scope, source)).fetchone()
        return row[0] if row else None


def process(scope: str, source: str, items: Iterable[dict], now: float, *, mark_seen: bool = True,
            complete: bool = True, eligible: Callable[[dict], bool] | None = None, desktop: bool = False,
            first_days: int | None = 7, fixed_baseline: bool = False,
            checkpoint: float | None = None) -> tuple[bool, list[dict]]:
    """Claim fresh items from an already fetched source, returning (first scan, eligible items).

    An incomplete marked scan can claim the items it did read. Only a complete marked scan
    establishes the baseline, advances its checkpoint, and prunes long-absent items.
    Mail keeps its original cutoff even when older messages later appear in its cache.
    """
    with _transaction(mark_seen) as db:
        identity = (scope, source)
        row = db.execute("SELECT baseline, initialized FROM sources WHERE scope=? AND source=?", identity).fetchone() if db else None
        first = row is None or not row[1]
        baseline = now - first_days * _DAY if first_days is not None else None
        if row:
            baseline = row[0]
        cutoff = baseline if first or fixed_baseline else None
        observed = set()
        fresh = []
        for item in items:
            key = item["key"]
            if key in observed:
                continue
            observed.add(key)
            if db and db.execute("SELECT 1 FROM seen WHERE scope=? AND source=? AND item_key=?",
                                 (*identity, key)).fetchone():
                continue
            if cutoff is not None and item["ts"] < cutoff:
                continue
            if eligible is None or eligible(item):
                fresh.append(item)

        if mark_seen:
            db.executemany("INSERT INTO seen (scope, source, item_key, last_visible) VALUES (?, ?, ?, ?) "
                           "ON CONFLICT (scope, source, item_key) DO UPDATE SET "
                           "last_visible=max(last_visible, excluded.last_visible)",
                           ((*identity, key, now) for key in observed))
            db.execute("INSERT INTO sources (scope, source, baseline, initialized) VALUES (?, ?, ?, ?) "
                       "ON CONFLICT (scope, source) DO UPDATE SET initialized=max(initialized, excluded.initialized)",
                       (*identity, baseline, int(complete)))
            if complete:
                if checkpoint is not None:
                    db.execute("UPDATE sources SET checkpoint=? WHERE scope=? AND source=? "
                               "AND (checkpoint IS NULL OR checkpoint<?)", (checkpoint, *identity, checkpoint))
                db.execute("DELETE FROM seen WHERE scope=? AND source=? AND last_visible<=?",
                           (*identity, now - _KEEP_DAYS * _DAY))
            if desktop:
                for item in fresh:
                    title = item.get("title") or ("Due soon: " + item["name"] if item.get("name") else source)
                    db.execute("INSERT INTO outbox (scope, source, item_key, title) VALUES (?, ?, ?, ?) "
                               "ON CONFLICT (scope, source, item_key) DO NOTHING", (*identity, item["key"], title))
        return first, fresh


def pending(scopes: Iterable[str]) -> list[tuple[int, str]]:
    """Read the current accounts' pending desktop summaries in discovery order."""
    scopes = tuple(set(scopes))
    if not scopes:
        return []
    with _transaction(False) as db:
        if db is None:
            return []
        placeholders = ",".join("?" for _ in scopes)
        return db.execute(f"SELECT id, title FROM outbox WHERE scope IN ({placeholders}) ORDER BY id", scopes).fetchall()


def claim_pending(scopes: Iterable[str], now: float | None = None,
                  lease_seconds: float = OUTBOX_LEASE_SECONDS) -> list[tuple[int, str]]:
    """Lease available desktop notifications so concurrent watchers cannot deliver the same batch."""
    scopes = tuple(set(scopes))
    if not scopes:
        return []
    placeholders = ",".join("?" for _ in scopes)
    with _transaction(True) as db:
        now = time.time() if now is None else now
        rows = db.execute(f"SELECT id, title FROM outbox WHERE scope IN ({placeholders}) "
                          "AND claimed_until<=? ORDER BY id", (*scopes, now)).fetchall()
        db.executemany("UPDATE outbox SET claimed_until=? WHERE id=?",
                       ((now + lease_seconds, row_id) for row_id, _ in rows))
        return rows


def ack(ids: Iterable[int], *, claimed_until: float | None = None) -> None:
    """Remove only the entries actually handed off to the desktop command."""
    ids = tuple(ids)
    if ids:
        with _transaction(True) as db:
            db.executemany("DELETE FROM outbox WHERE id=? AND (? IS NULL OR claimed_until=?)",
                           ((i, claimed_until, claimed_until) for i in ids))


def release(ids: Iterable[int], *, claimed_until: float | None = None) -> None:
    """Make a failed delivery available again, unless another watcher has reclaimed it."""
    ids = tuple(ids)
    if ids:
        with _transaction(True) as db:
            db.executemany("UPDATE outbox SET claimed_until=0 WHERE id=? AND (? IS NULL OR claimed_until=?)",
                           ((i, claimed_until, claimed_until) for i in ids))

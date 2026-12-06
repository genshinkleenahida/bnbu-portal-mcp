"""Plain-text information on iSpace: announcements, course page text, notifications, keyword search. Read-only."""
import logging
import re
from contextlib import contextmanager

from .client import ISpace, ISpaceError, fmt_time, html_to_text

# Default search: exam times / scope, in English and Chinese.
EXAM = (r"\bexam|\bmid-?terms?\b|\bfinals?\b|\bquiz|\btests?\b|\bassessment|"
        r"考试|考場|考场|期中|期末|测验|測驗|小测|开卷|闭卷|考核|补考|重考")


def _names(c: ISpace, courseids) -> dict:
    names = {x["id"]: x["fullname"] for x in c.courses()}
    return {int(i): names.get(int(i), str(i)) for i in courseids} if courseids else names


def _report(errors, message):
    if errors is None:
        logging.getLogger(__name__).warning("%s", message)
    else:
        errors.append(message)


@contextmanager
def _collect_row(errors, kind, row, id_field="id"):
    """Keep siblings collected from the same Moodle response if one row is unavailable."""
    try:
        yield
    except ISpaceError as exc:
        reason = str(exc)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
        reason = "invalid response from iSpace"
    else:
        return
    identifier = row.get(id_field, "?") if isinstance(row, dict) else "?"
    _report(errors, f"{kind} {identifier}: {reason}")


def _list(value, name):
    if not isinstance(value, list):
        raise ISpaceError(f"Expected an iSpace list for {name}.")
    return value


def _warnings(response, errors, where):
    warnings = response.get("warnings", [])
    if not isinstance(warnings, list):
        _report(errors, f"{where}: invalid warnings from iSpace")
        return
    for warning in warnings:
        message = (warning.get("message") or warning.get("warningcode")) if isinstance(warning, dict) else None
        _report(errors, f"{where}: {message or 'incomplete result'}")


def _result_rows(response, key, where, errors):
    if not isinstance(response, dict):
        raise ISpaceError(f"Invalid iSpace response for {key}.")
    _warnings(response, errors, where)
    return _list(response.get(key), key)


def _posts_from_discussion(c, discussion, forum, course, max_chars, errors):
    did = int(discussion["discussion"])
    if int(discussion.get("numreplies") or 0):
        result = c.call("mod_forum_get_discussion_posts", discussionid=did)
        raw = _result_rows(result, "posts", f"discussion {did}", errors)
    else:
        raw = [{"id": discussion["id"], "subject": discussion["name"], "message": discussion["message"],
                "timecreated": discussion["created"], "author": {"fullname": discussion.get("userfullname")}}]
    for post in raw:
        with _collect_row(errors, f"discussion {did} post", post):
            ts = int(post.get("timecreated") or 0)
            yield {"id": int(post["id"]), "discussion": did, "course": course, "forum": forum,
                   "title": html_to_text(post.get("subject")), "author": (post.get("author") or {}).get("fullname"),
                   "date": fmt_time(ts), "ts": ts, "text": html_to_text(post.get("message"))[:max_chars or None]}


# Keep watch bounded on large forums. The next page is probed before reporting a truncated scan.
_NOTICE_FORUM_PAGES = 3


def _forum_posts(c, forum, course, per_forum, max_chars, since, errors):
    fid = int(forum["id"])
    seen = set()
    pages = 1 if since is None else _NOTICE_FORUM_PAGES + 1
    for page in range(pages):
        result = c.call("mod_forum_get_forum_discussions", forumid=fid, page=page, perpage=per_forum)
        discussions = _result_rows(result, "discussions", f"forum {fid}", errors)
        probe = page == _NOTICE_FORUM_PAGES
        overlap = False
        past_window = False
        truncated = False
        for discussion in discussions:
            with _collect_row(errors, "discussion", discussion, "discussion"):
                did = int(discussion["discussion"])
                if did in seen:
                    overlap = True
                    continue
                seen.add(did)
                if since is not None and discussion.get("timemodified"):
                    # Moodle sorts pinned, then starred, then ordinary discussions by
                    # last activity (including scheduled release when enabled). Only
                    # an older row in the last group proves subsequent pages are old.
                    modified = int(discussion["timemodified"])
                    last_activity = max(modified, int(discussion.get("timestart") or 0))
                    if last_activity < since:
                        if (discussion.get("pinned") in (False, 0) and discussion.get("starred") in (False, 0)
                                and discussion.get("canfavourite") in (True, 1)):
                            past_window = True
                        if page:
                            continue
                if probe:
                    truncated = True
                    continue
                yield from _posts_from_discussion(c, discussion, forum.get("name"), course, max_chars, errors)
        if overlap:
            raise ISpaceError("Overlapping discussion pages; coverage uncertain.")
        if truncated or (probe and not past_window and len(discussions) == per_forum):
            raise ISpaceError(f"More than {page * per_forum} discussions; further coverage unverified.")
        if past_window or (len(discussions) < per_forum and not result.get("warnings")):
            return


def announcements(c: ISpace, courseids=None, per_forum: int = 20, max_chars: int = 2000,
                  *, _errors=None, _since=None) -> list[dict]:
    """Forum posts (announcements included) of the courses, newest first, as plain text."""
    names, posts = _names(c, courseids), []
    forums = c.call("mod_forum_get_forums_by_courses", courseids=list(names))
    for forum in _list(forums, "forums"):
        with _collect_row(_errors, "forum", forum):
            course = names.get(int(forum["course"]))
            posts.extend(_forum_posts(c, forum, course, per_forum, max_chars, _since, _errors))
    return sorted(posts, key=lambda x: x["ts"], reverse=True)


def _module_text(c, names, kind, max_chars, errors=None):
    key = kind + "s"
    response = c.call(f"mod_{kind}_get_{key}_by_courses", courseids=list(names))
    rows = []
    for x in _result_rows(response, key, kind, errors):
        with _collect_row(errors, kind, x):
            if x.get("visible", 1):
                text = html_to_text((x.get("intro") or "") + "\n" + (x.get("content") or ""))
                if text:
                    ts = int(x.get("timemodified") or 0)
                    rows.append({"id": x["id"], "course": names.get(int(x["course"])), "kind": kind,
                                 "name": html_to_text(x["name"]), "date": fmt_time(ts), "ts": ts,
                                 "text": text[:max_chars or None]})
    return rows


def course_text(c: ISpace, courseids=None, max_chars: int = 2000) -> list[dict]:
    """Text on course pages: section summaries, labels, pages and activity descriptions."""
    names, items = _names(c, courseids), []

    def add(cid, kind, name, raw, ts=0, ref=None):
        text = html_to_text(raw)
        if text:
            items.append({"id": ref, "course": names.get(int(cid)), "kind": kind, "name": html_to_text(name),
                          "date": fmt_time(ts), "ts": ts or 0, "text": text[:max_chars or None]})

    for cid in names:
        try:
            sections = _list(c.call("core_course_get_contents", courseid=cid), "sections")
        except ISpaceError as exc:
            _report(None, f"course {cid}: {exc}")
            continue
        for s in sections:
            with _collect_row(None, f"course {cid} section", s):
                add(cid, "section", s.get("name"), s.get("summary"), ref=s["id"])
                for m in _list(s.get("modules", []), "modules"):
                    with _collect_row(None, "module", m):
                        if m.get("modname") not in ("label", "page"):  # those are read in full below
                            add(cid, m["modname"], m["name"], m.get("description"), ref=m["id"])
    for kind in ("label", "page"):
        try:
            items.extend(_module_text(c, names, kind, max_chars))
        except ISpaceError as exc:
            _report(None, f"{kind}: {exc}")
    return items


def _message_row(m, read, max_chars):
    ts = int(m.get("timecreated") or 0)
    return {"id": m["id"], "title": html_to_text(m.get("subject")), "from": m.get("userfromfullname"),
            "date": fmt_time(ts), "ts": ts, "read": bool(m.get("timeread")) if read == 2 else bool(read),
            "text": html_to_text(m.get("fullmessagehtml") or m.get("fullmessage"))[:max_chars or None]}


def notifications(c: ISpace, limit: int = 20, kind: str = "notifications", max_chars: int = 2000) -> list[dict]:
    """Notifications (kind='notifications') or direct messages (kind='conversations'), newest first.
    Nothing is marked as read."""
    out = []
    for read in (0, 1):
        response = c.call("core_message_get_messages", useridto=c.userid(), useridfrom=0, type=kind, read=read,
                          newestfirst=1, limitnum=limit)
        for m in _result_rows(response, "messages", kind, None):
            with _collect_row(None, kind, m):
                out.append(_message_row(m, read, max_chars))
    return sorted(out, key=lambda x: x["ts"], reverse=True)[:limit]


def _messages_since(c, kind, since, errors):
    """Page both read states together so changing a message's read flag cannot move its offset."""
    uid, rows = c.userid(), {}
    page_size = 50

    def scan(read, problems):
        """Return in-range IDs and whether the first request failed."""
        offset, limit = 0, page_size
        seen_ids = set()
        last_ts = None
        while True:
            try:
                response = c.call("core_message_get_messages", useridto=uid, useridfrom=0, type=kind,
                                  read=read, newestfirst=1, limitfrom=offset, limitnum=limit)
            except ISpaceError as e:
                problems.append(f"{kind} read={read} offset={offset}: {e}")
                return seen_ids & rows.keys(), offset == 0
            try:
                page = _result_rows(response, "messages", kind, problems)
            except ISpaceError as exc:
                problems.append(f"{kind} read={read} offset={offset}: {exc}")
                break
            ids, timestamps = set(), []
            previous_errors = len(problems)
            for m in page:
                with _collect_row(problems, f"{kind} read={read} offset={offset} message", m):
                    ts = int(m["timecreated"])
                    ids.add(m["id"])
                    timestamps.append(ts)
                    if ts >= since:
                        rows[m["id"]] = _message_row(m, read, 300)
            if len(problems) != previous_errors:
                break
            if timestamps and (timestamps != sorted(timestamps, reverse=True)
                               or last_ts is not None and timestamps[0] > last_ts):
                problems.append(f"{kind} read={read} offset={offset}: order changed; coverage uncertain")
                break
            if seen_ids.intersection(ids) or len(ids) != len(page):
                problems.append(f"{kind} read={read} offset={offset}: overlapping pages; coverage uncertain")
                break
            seen_ids.update(ids)
            if timestamps:
                last_ts = timestamps[-1]
            if not limit or last_ts is not None and last_ts < since:
                break
            if len(page) < limit:
                if kind == "notifications":
                    break
                # Moodle filters deleted conversations and split read states after
                # SQL pagination. Only an unbounded suffix can certify EOF beyond
                # an empty page. Advance by the raw page size even on a short page.
                if not page:
                    limit = 0
            offset += page_size
        return seen_ids & rows.keys(), False

    version = getattr(c, "moodle_version", None)
    combined_errors = []
    if version is not None and version >= 2022041900:
        _, failed_at_start = scan(2, combined_errors)
        if not failed_at_start:
            errors.extend(combined_errors)
            return rows.values()

    # Pre-4.0 sites use separate read states. Compare unread IDs on either
    # side of the read scan to detect movement between the partitions.
    before, _ = scan(0, errors)
    scan(1, errors)
    after, _ = scan(0, errors)
    if before != after:
        errors.append(f"{kind}: unread messages changed during the split scan; retry to verify coverage")
    if errors:
        errors[:0] = combined_errors
    return rows.values()


def notice_source(c: ISpace, source: str, since: float) -> tuple[list[dict], list[str]]:
    """Collect one reminder source and its diagnostics; 'since' includes the whole boundary second."""
    items, errors = [], []
    try:
        if source == "announcement":
            rows = announcements(c, max_chars=300, _errors=errors, _since=since)
        elif source in ("label", "page"):
            rows = _module_text(c, _names(c, None), source, 300, errors)
        else:
            kind = {"notification": "notifications", "message": "conversations"}[source]
            rows = _messages_since(c, kind, int(since), errors)
        for x in rows:
            if source == "announcement":
                key = f"post:{x['discussion']}:{x['id']}"
            elif source in ("label", "page"):
                if not x["ts"]:
                    continue
                key = f"{source}:{x['id']}:{x['ts']}"
            else:
                key = f"{source}:{x['id']}"
            items.append({"key": key, "source": source, "course": x.get("course"),
                          "title": x.get("title") or x.get("name"), "date": x["date"], "ts": x["ts"],
                          "text": x["text"]})
    except ISpaceError as e:
        errors.append(str(e))
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        errors.append(f"{source}: invalid response from iSpace")
    return items, errors


def search_text(c: ISpace, keywords=None, courseids=None, messages: bool = True) -> list[dict]:
    """Search announcements, course text and (optionally) notifications/messages. No keywords = exam words."""
    pat = re.compile("|".join(map(re.escape, keywords)) if keywords else EXAM, re.I)
    rows = [("announcement", x["title"], x) for x in announcements(c, courseids, max_chars=0)]
    rows += [(x["kind"], x["name"], x) for x in course_text(c, courseids, max_chars=0)]
    for kind, label in (("notifications", "notification"), ("conversations", "message")):
        rows += [(label, x["title"], x) for x in notifications(c, 50, kind, 0)] if messages else []
    out = []
    for source, title, x in rows:
        flat, hits, end = re.sub(r"\s+", " ", title + "\n" + x["text"]), [], 0
        for m in pat.finditer(flat):
            if m.start() >= end and len(hits) < 3:
                end = m.end() + 90
                hits.append(flat[max(0, m.start() - 90):end])
        if hits:
            out.append({"source": source, "course": x.get("course"), "title": title, "date": x["date"], "ts": x["ts"],
                        "snippets": hits})
    return sorted(out, key=lambda x: x["ts"], reverse=True)

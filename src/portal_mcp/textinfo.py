"""Plain-text information on iSpace: announcements, course page text, notifications, keyword search. Read-only."""
import hashlib
import re
from concurrent.futures import ThreadPoolExecutor

from .client import ISpace, ISpaceError, MOODLE_4_0, fmt_time, html_to_text

# Default search: exam times / scope, in English and Chinese.
EXAM = (r"\bexam|\bmid-?terms?\b|\bfinals?\b|\bquiz|\btests?\b|\bassessment|"
        r"考试|考場|考场|期中|期末|测验|測驗|小测|开卷|闭卷|考核|补考|重考")

# The AJAX service rejects mobile-only functions with these codes. A real outage uses another code
# and must stay an error so reminder state is not advanced from a partial read.
_AJAX_MISSING = {"accessexception", "servicenotavailable"}


def _ajax_method_missing(exc: ISpaceError) -> bool:
    return getattr(exc, "errorcode", "") in _AJAX_MISSING


def _names(c: ISpace, courseids) -> dict:
    names = {x["id"]: x["fullname"] for x in c.courses()}
    return {int(i): names.get(int(i), str(i)) for i in courseids} if courseids else names


def _warnings(response, errors, where):
    if errors is not None:
        for w in response.get("warnings", []):
            errors.append(f"{where}: {w.get('message') or w.get('warningcode') or 'incomplete result'}")


def _announcements_from_pages(c: ISpace, names: dict, per_forum: int, max_chars: int, *, errors=None) -> list[dict]:
    """Forum HTML used when mod_forum_* is unavailable on the AJAX service."""
    tasks = _visible_modules(c._course_states_map(names), names, "forum", errors)

    def fetch(cname, cm):
        return c.forum_posts(int(cm["id"]), cname, max_chars, limit=per_forum)

    tasks = ((cm["id"], cname, cm) for _, cname, cm in tasks)
    return sorted(_from_pages(tasks, fetch, "forum", errors), key=lambda x: x["ts"], reverse=True)


def _visible_modules(states, names, kind, errors):
    for cid, state in states.items():
        if isinstance(state, ISpaceError):
            if errors is not None:
                errors.append(f"course {cid}: {state}")
            continue
        for cm in state.get("cm") or []:
            if cm.get("module") == kind and cm.get("uservisible", True):
                yield cid, names[cid], cm


def _from_pages(tasks, fetch, kind, errors):
    def attempt(task):
        ref, *args = task
        try:
            return fetch(*args), None
        except ISpaceError as e:
            return [], f"{kind} {ref}: {e}"

    rows = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for result, error in pool.map(attempt, tasks):
            rows.extend(result)
            if error and errors is not None:
                errors.append(error)
    return rows


def announcements(c: ISpace, courseids=None, per_forum: int = 20, max_chars: int = 2000,
                  *, _errors=None) -> list[dict]:
    """Forum posts (announcements included) of the courses, newest first, as plain text."""
    names, posts = _names(c, courseids), []
    try:
        forums = c.call("mod_forum_get_forums_by_courses", courseids=list(names))
    except ISpaceError as e:
        if _ajax_method_missing(e):
            return _announcements_from_pages(c, names, per_forum, max_chars, errors=_errors)
        if _errors is not None:
            _errors.append(f"forums: {e}")
        return []
    for f in forums:
        try:
            result = c.call("mod_forum_get_forum_discussions", forumid=f["id"], perpage=per_forum)
        except ISpaceError as e:
            if _errors is not None:
                _errors.append(f"forum {f['id']}: {e}")
            continue
        _warnings(result, _errors, f"forum {f['id']}")
        for d in result["discussions"]:
            if d.get("numreplies"):
                try:
                    result = c.call("mod_forum_get_discussion_posts", discussionid=d["discussion"])
                except ISpaceError as e:
                    if _errors is not None:
                        _errors.append(f"discussion {d['discussion']}: {e}")
                    continue
                _warnings(result, _errors, f"discussion {d['discussion']}")
                raw = result["posts"]
            else:
                raw = [{"id": d["id"], "subject": d["name"], "message": d["message"], "timecreated": d["created"],
                        "author": {"fullname": d.get("userfullname")}}]
            for p in raw:
                ts = p.get("timecreated") or 0
                posts.append({"id": p["id"], "discussion": d["discussion"], "course": names.get(f["course"]),
                              "forum": f.get("name"), "title": html_to_text(p.get("subject")),
                              "author": (p.get("author") or {}).get("fullname"), "date": fmt_time(ts), "ts": ts,
                              "text": html_to_text(p.get("message"))[:max_chars or None]})
    return sorted(posts, key=lambda x: x["ts"], reverse=True)


def _modules_from_pages(c: ISpace, names: dict, kind: str, max_chars: int, *, errors=None, states=None) -> list[dict]:
    if states is None:
        states = c._course_states_map(names)
    tasks = _visible_modules(states, names, kind, errors)
    if kind == "label":
        courses = {cid: cname for cid, cname, _ in tasks}

        def fetch(cid, cname):
            return [row for row in c.course_page_texts(cid, cname, max_chars, _state=states[cid])
                    if row["kind"] == "label"]

        return _from_pages(((cid, cid, cname) for cid, cname in courses.items()), fetch, kind, errors)

    def fetch(cname, cm):
        row = c.page_text(int(cm["id"]), cname, cm.get("name") or "", max_chars)
        return [row] if row else []

    return _from_pages(((cm["id"], cname, cm) for _, cname, cm in tasks), fetch, kind, errors)


def _module_text(c, names, kind, max_chars, errors=None, *, states=None):
    if not names:
        return []
    key = kind + "s"
    try:
        response = c.call(f"mod_{kind}_get_{key}_by_courses", courseids=list(names))
    except ISpaceError as e:
        if _ajax_method_missing(e):
            return _modules_from_pages(c, names, kind, max_chars, errors=errors, states=states)
        raise
    _warnings(response, errors, kind)
    rows = []
    for x in response[key]:
        if x.get("visible", 1):
            text = html_to_text((x.get("intro") or "") + "\n" + (x.get("content") or ""))
            if text:
                ts = x.get("timemodified") or 0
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

    web_courses = {}
    for cid, cname in names.items():
        try:
            for s in c.call("core_course_get_contents", courseid=cid):
                add(cid, "section", s.get("name"), s.get("summary"), ref=s["id"])
                for m in s.get("modules", []):
                    if m.get("modname") not in ("label", "page"):  # those are read in full below
                        add(cid, m["modname"], m["name"], m.get("description"), ref=m["id"])
        except ISpaceError as e:
            if _ajax_method_missing(e):
                web_courses[cid] = cname

    states = c._course_states_map(names) if web_courses else None
    if web_courses:
        def fetch(cid, cname):
            state = states[cid]
            return c.course_page_texts(cid, cname, max_chars, _state={} if isinstance(state, ISpaceError) else state)

        tasks = ((cid, cid, cname) for cid, cname in web_courses.items())
        items.extend(_from_pages(tasks, fetch, "course", None))
    label_names = {cid: cname for cid, cname in names.items() if cid not in web_courses}
    for kind, course_names in (("label", label_names), ("page", names)):
        try:
            course_states = {cid: states[cid] for cid in course_names} if states is not None else None
            items.extend(_module_text(c, course_names, kind, max_chars, states=course_states))
        except ISpaceError:
            pass
    return items


def _message_row(m, read, max_chars):
    ts = m.get("timecreated") or 0
    return {"id": m["id"], "title": html_to_text(m.get("subject")), "from": m.get("userfromfullname"),
            "date": fmt_time(ts), "ts": ts, "read": bool(m.get("timeread")) if read == 2 else bool(read),
            "text": html_to_text(m.get("fullmessagehtml") or m.get("fullmessage"))[:max_chars or None]}


def _message_session(c):
    with c._auth_lock:
        uid = c.userid()
        version = c.moodle_version
        # Older sites can silently treat read=2 as read=1 and omit unread messages.
        try_combined = version is not None and version >= MOODLE_4_0 and c._read2_supported is not False
        return uid, c.session_generation, try_combined


def _remember_read2(c, generation, supported):
    with c._auth_lock:
        if generation == c.session_generation and (supported or c._read2_supported is None):
            c._read2_supported = supported


def notifications(c: ISpace, limit: int = 20, kind: str = "notifications", max_chars: int = 2000) -> list[dict]:
    """Notifications (kind='notifications') or direct messages (kind='conversations'), newest first.
    Nothing is marked as read."""
    uid, generation, try_combined = _message_session(c)

    def fetch(read):
        data = c.call("core_message_get_messages", useridto=uid, useridfrom=0, type=kind, read=read,
                      newestfirst=1, limitnum=limit)
        try:
            problems = []
            _warnings(data, problems, kind)
            if problems:
                raise ISpaceError(problems[0])
            messages = data["messages"]
            if isinstance(messages, list):
                return [_message_row(m, read, max_chars) for m in messages]
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            pass
        raise ISpaceError(f"{kind}: invalid message response")

    if try_combined:
        try:
            out = fetch(2)
        except ISpaceError:
            out = fetch(0) + fetch(1)
            _remember_read2(c, generation, False)
        else:
            _remember_read2(c, generation, True)
    else:
        out = fetch(0) + fetch(1)
    return sorted(out, key=lambda x: x["ts"], reverse=True)[:limit]


def _messages_since(c, kind, since, errors):
    """Page both read states together so changing a message's read flag cannot move its offset."""
    uid, generation, try_combined = _message_session(c)
    rows = {}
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
                _warnings(response, problems, kind)
                page = response["messages"]
                if not isinstance(page, list):
                    raise TypeError
                ids = {m["id"] for m in page}
                timestamps = [m["timecreated"] for m in page]
                for m in page:
                    if m["timecreated"] >= since:
                        rows[m["id"]] = _message_row(m, read, 300)
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                problems.append(f"{kind} read={read} offset={offset}: invalid message response")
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

    combined_errors = []
    if try_combined:
        _, failed_at_start = scan(2, combined_errors)
        if not failed_at_start:
            if not combined_errors:
                _remember_read2(c, generation, True)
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
    elif combined_errors:
        _remember_read2(c, generation, False)
    return rows.values()


def notice_source(c: ISpace, source: str, since: float) -> tuple[list[dict], list[str]]:
    """Collect one reminder source and its diagnostics; 'since' includes the whole boundary second."""
    items, errors = [], []
    try:
        if source == "announcement":
            rows = announcements(c, max_chars=0, _errors=errors)
        elif source in ("label", "page"):
            rows = _module_text(c, _names(c, None), source, 300, errors)
        else:
            kind = {"notification": "notifications", "message": "conversations"}[source]
            rows = _messages_since(c, kind, int(since), errors)
        for x in rows:
            if source == "announcement":
                if x["discussion"] == 0 and not x["ts"]:
                    digest = hashlib.sha256(x["text"].encode("utf-8")).hexdigest()[:12]
                    key = f"intro:{x['id']}:{digest}"
                elif x["ts"]:
                    key = f"post:{x['discussion']}:{x['id']}"
                else:
                    continue
            elif source in ("label", "page"):
                if not x["ts"]:
                    continue
                key = f"{source}:{x['id']}:{x['ts']}"
            else:
                key = f"{source}:{x['id']}"
            items.append({"key": key, "source": source, "course": x.get("course"),
                          "title": x.get("title") or x.get("name"), "date": x["date"], "ts": x["ts"],
                          "text": x["text"][:300]})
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
    if messages:
        for kind, label in (("notifications", "notification"), ("conversations", "message")):
            try:
                rows += [(label, x["title"], x) for x in notifications(c, 50, kind, 0)]
            except ISpaceError:
                pass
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

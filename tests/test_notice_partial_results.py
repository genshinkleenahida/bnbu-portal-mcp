import conftest

from portal_mcp import notices, tools
from portal_mcp.textinfo import announcements, notice_source, search_text


class Forums:
    def courses(self):
        return [{"id": 1, "fullname": "Course"}]

    def call(self, fn, **params):
        if fn == "mod_forum_get_forums_by_courses":
            return [{"id": 3, "course": 1}, {"course": 1}, {"id": 4, "course": 1}, {"id": 5, "course": 1}]
        if fn == "mod_forum_get_forum_discussions":
            if params["forumid"] == 4:
                return {"discussions": {}}
            if params["forumid"] == 5:
                return {"discussions": [{"id": 82, "discussion": 8, "name": "Exam schedule",
                                         "message": "", "created": 3}]}
            return {"discussions": [{"discussion": 6, "numreplies": 1}, {}, {"discussion": 7, "numreplies": 1}]}
        if fn == "mod_forum_get_discussion_posts":
            if params["discussionid"] == 7:
                return {"warnings": []}
            return {"posts": [{"id": 60, "subject": "Exam", "timecreated": 1},
                              {"id": 61, "timecreated": "invalid"},
                              {"id": 62, "subject": "Exam", "timecreated": "2"}]}
        if fn == "core_course_get_contents":
            return []
        return {"pages": [], "labels": []}


def test_forum_rows_survive_failures_in_sibling_forums_discussions_and_posts(caplog):
    c = Forums()
    rows, errors = notice_source(c, "announcement", 0)
    assert [x["key"] for x in rows] == ["post:8:82", "post:6:62", "post:6:60"]
    assert len(errors) == 5
    assert any("discussion 6 post 61" in error for error in errors)
    assert any("forum 4" in error for error in errors)
    assert [x["id"] for x in announcements(c)] == [82, 62, 60]
    assert "forum 4" in caplog.text
    assert [x["ts"] for x in search_text(c, messages=False)] == [3, 2, 1]


def test_page_rows_survive_malformed_sibling_and_warning():
    class Pages(Forums):
        def call(self, fn, **params):
            return {"pages": [
                {"id": 4, "course": 1, "name": "Schedule", "content": "June", "timemodified": 90},
                {"id": 5, "course": 1, "content": "Missing name"},
                {"id": 6, "course": 1, "name": "Updated", "content": "July", "timemodified": "99"}],
                "warnings": [None]}

    rows, errors = notice_source(Pages(), "page", 0)
    assert [row["key"] for row in rows] == ["page:4:90", "page:6:99"]
    assert errors == ["page: incomplete result", "page 5: invalid response from iSpace"]


def test_empty_first_failed_scan_keeps_the_original_window(site, monkeypatch):
    original, now = conftest.moodle, conftest.NOW
    online = False

    def moodle(fn, params):
        if fn == "core_message_get_messages" and params["type"] == "notifications":
            if not online:
                return {"exception": "unavailable", "message": "Notifications offline"}
            return {"messages": [{"id": 12, "timecreated": now - 6 * 86400}]}
        return original(fn, params)

    monkeypatch.setattr(conftest, "moodle", moodle)
    c = tools.client()
    first = notices.new_notices(c, now=now)
    assert first["sources"]["notification"]["status"] == "error"
    online = True
    retry = notices.new_notices(c, now=now + 3 * 86400)
    assert retry["sources"]["notification"] == {"status": "ok", "first_run": True}
    assert [n["key"] for n in retry["notices"] if n["source"] == "notification"] == ["notification:12"]


def test_notification_page_keeps_valid_siblings_without_claiming_coverage():
    class Messages:
        moodle_version = 2024100700

        def userid(self):
            return 7

        def call(self, fn, **params):
            return {"messages": [{"id": 1, "timecreated": "101"}, {"timecreated": 100},
                                 {"id": 3, "timecreated": 99}]}

    rows, errors = notice_source(Messages(), "notification", 98)
    assert [row["key"] for row in rows] == ["notification:1", "notification:3"]
    assert len(errors) == 1 and "offset=0" in errors[0]


def test_course_text_survives_malformed_sections_and_modules():
    from portal_mcp.textinfo import course_text

    class Contents(Forums):
        def call(self, fn, **params):
            if fn == "core_course_get_contents":
                return [None, {"id": 1, "name": "General", "summary": "Hello", "modules": [
                    {}, {"id": 2, "name": "Task", "modname": "assign", "description": "Submit in June"}]}]
            return super().call(fn, **params)

    assert [row["id"] for row in course_text(Contents())] == [1, 2]


class BusyForum(Forums):
    def __init__(self, count, repeat=False):
        self.count, self.repeat = count, repeat
        self.pages = []
        self.discussions = [{"id": i, "discussion": i, "name": f"Notice {i}", "message": "Updated", "created": 100}
                            for i in range(1, count + 1)]

    def call(self, fn, **params):
        if fn == "mod_forum_get_forums_by_courses":
            return [{"id": 10, "course": 1}]
        assert fn == "mod_forum_get_forum_discussions"
        page, size = params["page"], params["perpage"]
        self.pages.append(page)
        offset = 0 if self.repeat else size * page
        return {"discussions": self.discussions[offset:offset + size]}


def test_reminders_cover_extra_pages_including_the_boundary_second():
    c = BusyForum(23)
    assert len(announcements(c)) == 20 and c.pages == [0]
    rows, errors = notice_source(c, "announcement", 100)
    assert not errors and len(rows) == 23 and c.pages == [0, 0, 1]
    assert rows[-1]["key"] == "post:23:23"


def test_forum_reminders_probe_the_limit_and_report_incomplete_or_overlapping_pages():
    for count in (60, 61):
        c = BusyForum(count)
        rows, errors = notice_source(c, "announcement", 100)
        assert len(rows) == 60 and c.pages == [0, 1, 2, 3]
        assert bool(errors) == (count > 60)
    c = BusyForum(21, repeat=True)
    rows, errors = notice_source(c, "announcement", 100)
    assert len(rows) == 20 and c.pages == [0, 1]
    assert "Overlapping" in errors[0]


def test_extra_forum_pages_skip_historical_threads_but_include_scheduled_discussions():
    c = BusyForum(23)
    c.discussions[20].update(timemodified=90, numreplies=8)
    c.discussions[21].update(created=90, timemodified=91, timestart=101)
    rows, errors = notice_source(c, "announcement", 100)
    assert not errors
    assert {r["key"] for r in rows if r["key"] in {"post:21:21", "post:22:22"}} == {"post:22:22"}


def test_old_pinned_and_starred_threads_cannot_hide_recent_posts_on_next_page():
    c = BusyForum(72)
    for thread in c.discussions[:10]:
        thread.update(timemodified=80, pinned=True, starred=False)
    for thread in c.discussions[10:20]:
        thread.update(timemodified=89, pinned=False, starred=True)
    for thread in c.discussions[20:]:
        thread.update(timemodified=90, pinned=False, starred=False, canfavourite=True)
    c.discussions[20].update(timestart=100)
    rows, errors = notice_source(c, "announcement", 100)
    assert not errors and c.pages == [0, 1]
    assert rows[-1]["key"] == "post:21:21"


def test_full_recent_forum_window_can_be_certified_by_probing_an_older_next_page():
    c = BusyForum(90)
    for thread in c.discussions[60:]:
        thread.update(timemodified=80, pinned=False, starred=False, canfavourite=True)
    rows, errors = notice_source(c, "announcement", 100)
    assert not errors and len(rows) == 60 and c.pages == [0, 1, 2, 3]


def test_malformed_assignment_deadline_does_not_interrupt_other_watch_sources(site, monkeypatch):
    original = conftest.moodle

    def moodle(fn, params):
        data = original(fn, params)
        if fn == "mod_assign_get_assignments":
            data["courses"][0]["assignments"][0]["duedate"] = "not available"
        return data

    monkeypatch.setattr(conftest, "moodle", moodle)
    log, sent = [], []
    lines = notices.watch(tools.client(), deadlines=24, once=True, out=log.append,
                          push=lambda title, body: sent.append(body))
    assert "deadlines: Invalid assignment deadline data from iSpace." in log
    assert any("announcement [Course One]" in line for line in lines) and len(sent) == 1

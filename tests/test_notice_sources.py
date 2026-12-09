from threading import RLock

import pytest

from portal_mcp.client import ISpaceError
from portal_mcp.textinfo import notice_source, notifications


class Messages:
    moodle_version = 2024100700

    def __init__(self, times, *, deleted=()):
        self.rows = [{"id": i, "timecreated": ts, "timeread": 1 if i % 2 else 0, "subject": f"item {i}"}
                     for i, ts in enumerate(times)]
        self.deleted = set(deleted)
        self.calls = []
        self.fail = set()
        self.repeat = False
        self._auth_lock = RLock()
        self.session_generation = 0
        self._read2_supported = None

    def userid(self):
        return 7

    def call(self, fn, *, useridto, useridfrom, type, read, newestfirst, limitnum, limitfrom=0):
        assert (fn, useridto, useridfrom, newestfirst) == ("core_message_get_messages", 7, 0, 1)
        self.calls.append((read, limitfrom, limitnum))
        if (read, limitfrom) in self.fail:
            raise ISpaceError("temporarily unavailable")
        rows = self.rows
        if type == "notifications" and read != 2:
            rows = [r for r in rows if bool(r["timeread"]) == bool(read)]
        start = 0 if self.repeat else limitfrom
        rows = rows[start:start + limitnum if limitnum else None]
        if type == "conversations":
            rows = [r for r in rows if r["id"] not in self.deleted and
                    (read == 2 or bool(r["timeread"]) == bool(read))]
        return {"messages": rows}


@pytest.mark.parametrize("count", [50, 51, 113])
@pytest.mark.parametrize("source", ["notification", "message"])
def test_watch_scans_entire_boundary_second_across_pages(count, source):
    c = Messages([101] * 7 + [100] * (count - 7) + [99])
    rows, errors = notice_source(c, source, 100.8)
    assert not errors
    assert {x["key"] for x in rows} == {f"{source}:{i}" for i in range(count)}
    assert (2, 50, 50) in c.calls
    assert all(read == 2 for read, _, _ in c.calls)


def test_private_messages_can_have_a_completely_deleted_page():
    c = Messages([102] * 50 + [101, 99], deleted=range(50))
    rows, errors = notice_source(c, "message", 100)
    assert not errors and [r["key"] for r in rows] == ["message:50"]
    assert c.calls == [(2, 0, 50), (2, 50, 0)]


def test_failure_on_second_page_preserves_read_rows_and_can_retry():
    c = Messages([101] * 51)
    c.fail.add((2, 50))
    rows, errors = notice_source(c, "notification", 100)
    assert len(rows) == 50 and "offset=50" in errors[0]
    c.fail.clear()
    complete, errors = notice_source(c, "notification", 100)
    assert not errors and len(complete) == 51
    assert {r["key"] for r in complete} - {r["key"] for r in rows} == {"notification:50"}


def test_read_state_changes_during_paging_do_not_move_notifications():
    class Changing(Messages):
        def call(self, fn, **params):
            if params["limitfrom"]:
                self.rows[-1]["timeread"] = 1
                self.rows[1]["timeread"] = 0
            return super().call(fn, **params)

    rows, errors = notice_source(Changing([100] * 51), "notification", 99)
    assert len(rows) == 51 and not errors


def test_repeated_page_cannot_complete_a_scan():
    c = Messages([100] * 60)
    c.repeat = True
    rows, errors = notice_source(c, "notification", 99)
    assert len(rows) == 50 and "overlapping pages" in errors[0]
    assert len(c.calls) == 2


def test_split_read_failure_on_an_old_server_preserves_unread_rows():
    c = Messages([100] * 51)
    c.moodle_version = 2021051700
    c.fail.add((1, 0))
    rows, errors = notice_source(c, "message", 99)
    assert {r["key"] for r in rows} == {f"message:{i}" for i in range(0, 51, 2)}
    assert any("read=1" in e for e in errors)
    assert all(read != 2 for read, _, _ in c.calls)


@pytest.mark.parametrize(("version", "cached_support", "expected_calls"), [
    (2024100700, None, [(2, 0, 4)]),
    (2021051700, None, [(0, 0, 4), (1, 0, 4)]),
    (None, True, [(0, 0, 4), (1, 0, 4)]),
])
def test_public_list_honours_its_requested_limit(version, cached_support, expected_calls):
    c = Messages([100] * 60)
    c.moodle_version = version
    c._read2_supported = cached_support
    assert len(notifications(c, limit=4)) == 4
    assert c.calls == expected_calls


def test_discussion_failure_keeps_other_posts_from_the_same_forum():
    class Forums:
        def courses(self):
            return [{"id": 1, "fullname": "Course"}]

        def call(self, fn, **params):
            if fn == "mod_forum_get_forums_by_courses":
                return [{"course": 1, "id": 5, "name": "News"}]
            if fn == "mod_forum_get_forum_discussions":
                return {"discussions": [{"numreplies": 1, "discussion": 9},
                                        {"id": 13, "discussion": 10, "name": "Deadline", "message": "", "created": 100}]}
            assert fn == "mod_forum_get_discussion_posts"
            raise ISpaceError("discussion unavailable")

    rows, errors = notice_source(Forums(), "announcement", 0)
    assert [r["key"] for r in rows] == ["post:10:13"]
    assert len(errors) == 1 and "discussion 9" in errors[0]


def test_course_page_warning_keeps_visible_page_and_unchanged_public_key():
    class Pages:
        def courses(self):
            return [{"id": 1, "fullname": "Course"}]

        def call(self, fn, **params):
            assert fn == "mod_page_get_pages_by_courses"
            return {"pages": [{"id": 4, "course": 1, "name": "Schedule", "content": "March", "timemodified": 90}],
                    "warnings": [{"message": "Another page is unavailable"}]}

    rows, errors = notice_source(Pages(), "page", 0)
    assert [r["key"] for r in rows] == ["page:4:90"]
    assert errors == ["page: Another page is unavailable"]


def test_malformed_second_page_is_a_source_failure_and_keeps_first_page():
    class Broken(Messages):
        def call(self, fn, **params):
            if params["limitfrom"]:
                return {"warnings": []}
            return super().call(fn, **params)

    rows, errors = notice_source(Broken([100] * 51), "notification", 95)
    assert len(rows) == 50 and any("offset=50" in e for e in errors)


def test_legacy_stable_read_states_cover_all_private_messages():
    c = Messages([101] * 51 + [100])
    c.moodle_version = None
    rows, errors = notice_source(c, "message", 101)
    assert not errors and len(rows) == 51
    assert [read for read, offset, _ in c.calls if offset == 0] == [0, 1, 0]
    assert all(read in (0, 1) for read, _, _ in c.calls)


def test_legacy_read_state_change_keeps_partial_rows_without_advancing_scan():
    class Changing(Messages):
        moodle_version = None

        def call(self, fn, **params):
            if params["read"] == 1:
                self.rows[0]["timeread"] = 1
            return super().call(fn, **params)

    rows, errors = notice_source(Changing([101] * 4), "notification", 100)
    assert len(rows) == 4 and any("changed during the split scan" in e for e in errors)


def test_fallback_recovers_when_only_combined_read_is_unavailable():
    c = Messages([101] * 51)
    c.fail.add((2, 0))
    rows, errors = notice_source(c, "notification", 100)
    assert len(rows) == 51 and not errors

"""Regression tests for the portal, mail, and reminder hardening."""

import io
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest

from portal_mcp import cli, evaluation, html_parse, notice_state, notices, sm2, textinfo, tools
from portal_mcp._files import open_exclusive_binary
from portal_mcp.client import ISpace, ISpaceError, html_to_text, normalize_iso8601
from portal_mcp.mail import tools as mail
from portal_mcp.mail.eas import WINDOW_90D, WINDOW_ALL, Eas, MailError, MailNotConfigured
from portal_mcp.mail.wbxml import E, decode, encode
from portal_mcp.portal import APPS, Portal
from portal_mcp.textinfo import notifications
from conftest import PUB_HEX, assign_view, decrypt


@pytest.fixture
def ispace(monkeypatch):
    monkeypatch.setenv("ISPACE_URL", "https://ispace.test")
    monkeypatch.setenv("ISPACE_USERNAME", "test-student")
    monkeypatch.setenv("ISPACE_PASSWORD", "test-password")
    monkeypatch.delenv("ISPACE_TOKEN", raising=False)
    client = ISpace()
    with client.http:
        yield client


@pytest.fixture
def mock_http(monkeypatch):
    with ExitStack() as stack:
        def connect(client, handler):
            client.http.close()
            http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True,
                                cookies=client.http.cookies.jar)
            monkeypatch.setattr(client, "http", stack.enter_context(http))

        yield connect


@pytest.fixture
def mailbox(tmp_path):
    with ExitStack() as stack:
        def connect(handler):
            client = Eas("student@example.test", "test-password", host="https://mail.test",
                         directory=tmp_path / "mail", transport=httpx.MockTransport(handler))
            stack.enter_context(client.http)
            stack.callback(client.db.close)
            return client

        yield connect


def login_form():
    return httpx.Response(200, text='<form><input name="logintoken" value="test-login-token"></form>')


def dashboard(sesskey, markup="", *, cookie="test-cookie"):
    return httpx.Response(200, text=f'<script>M.cfg = {{"sesskey": "{sesskey}"}};</script>{markup}',
                          headers={"Set-Cookie": f"MoodleSession={cookie}; Path=/"})


def ajax_data(data):
    return httpx.Response(200, json=[{"error": False, "data": data}])


@pytest.mark.parametrize(("key", "error"), [
    ("0" * 128, "point"),
    ("04" + "00" * 62, "encoding"),
    ("gg" * 64, "encoding"),
], ids=["off-curve", "short-key", "non-hex"])
def test_sm2_rejects_invalid_public_keys(key, error):
    with pytest.raises(ValueError, match=f"Invalid SM2 public key {error}"):
        sm2.encrypt(key, b"test")


def test_sm2_accepts_whitespace_around_sso_key():
    assert decrypt(sm2.encrypt(f" \t{PUB_HEX}\r\n", b"test")) == "test"


@pytest.mark.parametrize("target", ["https://elsewhere.test/file.pdf", "http://ispace.test/file.pdf"])
def test_download_rejects_untrusted_redirect(ispace, mock_http, tmp_path, target):
    start = "https://ispace.test/pluginfile.php/file.pdf"

    def handler(request):
        assert str(request.url) == start
        return httpx.Response(302, headers={"Location": target})

    mock_http(ispace, handler)
    ispace._web_ok, ispace._sesskey = True, "test-sesskey"
    with pytest.raises(ISpaceError, match="untrusted origin"):
        ispace.download_file(start, str(tmp_path))
    assert list(tmp_path.iterdir()) == []


def test_download_streams_and_creates_destination_exclusively(ispace, mock_http, tmp_path, monkeypatch):
    original = tmp_path / "report.bin"
    destination = tmp_path / "report (1).bin"
    closed = []

    class Chunks(httpx.SyncByteStream):
        def __iter__(self):
            assert destination.is_file()
            yield b"first "
            yield b"second"

        def close(self):
            closed.append(True)

    def handler(request):
        if request.url.path == "/mod/resource/view.php":
            return httpx.Response(302, headers={"Location": "/pluginfile.php/report.bin"})
        assert request.url.path == "/pluginfile.php/report.bin"
        return httpx.Response(200, headers={"Content-Type": "application/octet-stream"}, stream=Chunks())

    def open_with_competing_writer(path):
        if path == original:
            original.write_bytes(b"existing file")
        return open_exclusive_binary(path)

    mock_http(ispace, handler)
    ispace._web_ok, ispace._sesskey = True, "test-sesskey"
    monkeypatch.setattr("portal_mcp.client.open_exclusive_binary", open_with_competing_writer)
    result = ispace.download_file("https://ispace.test/mod/resource/view.php?id=12", str(tmp_path))
    assert result == {"path": str(destination), "bytes": 12}
    assert original.read_bytes() == b"existing file"
    assert destination.read_bytes() == b"first second"
    assert closed


@pytest.mark.parametrize("redirect", ["javascript", "http"])
def test_portal_launch_rejects_untrusted_redirect(mock_http, redirect):
    client = Portal()
    client.url = {"sso": "https://sso.test", "mis": "https://mis.test", "oa": "https://oa.test"}

    def handler(request):
        assert request.url.host == "sso.test"
        if request.url.path == "/auth/account/app/list":
            return httpx.Response(200, json={"data": [{"url": APPS["mis"][0], "accountNameList": ["student"]}]})
        assert request.url.path.startswith("/auth/sso/login/")
        if redirect == "javascript":
            return httpx.Response(200, text='<body onload="redirect(\'https://elsewhere.test/\')"></body>')
        return httpx.Response(302, headers={"Location": "http://mis.test/home"})

    mock_http(client, handler)
    with pytest.raises(ISpaceError, match="untrusted origin"):
        client._launch("mis")


def test_portal_launch_detects_expired_sso_session(mock_http):
    client = Portal()
    client.url = {"sso": "https://sso.test", "mis": "https://mis.test", "oa": "https://oa.test"}

    def handler(request):
        assert request.url.host == "sso.test"
        if request.url.path == "/auth/account/app/list":
            return httpx.Response(200, json={"data": [{"url": APPS["mis"][0], "accountNameList": ["student"]}]})
        if request.url.path.startswith("/auth/sso/login/"):
            return httpx.Response(302, headers={"Location": "/auth/login"})
        assert request.url.path == "/auth/login"
        return httpx.Response(200, text="<html>Sign in</html>")

    mock_http(client, handler)
    client.signed_in = True
    with pytest.raises(ISpaceError, match="could not open MIS"):
        client._ensure("mis")
    assert "mis" not in client.ready


@pytest.mark.parametrize("target", ["https://other.test/target", "http://mis.test/target", "https://oa.test/target"])
def test_portal_rejects_unsafe_second_hop(mock_http, target):
    client = Portal()
    assert not client.http.follow_redirects
    client.url = {"sso": "https://sso.test", "mis": "https://mis.test", "oa": "https://oa.test"}
    client.ready.add("mis")
    seen = []

    def handler(request):
        seen.append(request.url.path)
        assert request.url.host == "mis.test" and request.url.scheme == "https"
        location = "/middle" if request.url.path == "/start" else target
        return httpx.Response(302, headers={"Location": location})

    mock_http(client, handler)
    with pytest.raises(ISpaceError, match="untrusted origin"):
        client.mis_get("/start")
    assert seen == ["/start", "/middle"]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_portal_redirected_post_drops_body_or_refuses_replay(mock_http, status):
    client = Portal()
    client.ready.add("mis")
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path, request.url.query, request.content))
        if request.url.path == "/start":
            return httpx.Response(status, headers={"Location": "/result?done=1"})
        return httpx.Response(200, text="done")

    mock_http(client, handler)
    if status in (307, 308):
        with pytest.raises(ISpaceError, match="replay"):
            client.mis_post("/start", {"section": "A"}, {"answer": "yes"})
    else:
        client.mis_post("/start", {"section": "A"}, {"answer": "yes"})
    assert requests[0] == ("POST", "/start", b"section=A", b"answer=yes")
    assert requests[1:] == ([] if status in (307, 308) else [("GET", "/result", b"done=1", b"")])


def test_portal_bounds_redirects(mock_http):
    client = Portal()
    client.ready.add("mis")
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(302, headers={"Location": "/loop"})

    mock_http(client, handler)
    with pytest.raises(ISpaceError, match="too many"):
        client.mis_get("/loop")
    assert seen == ["/loop"] * 11


def test_portal_does_not_replay_post_on_login_redirect(mock_http):
    client = Portal()
    client.signed_in = True
    client.ready.add("mis")
    seen = []

    def handler(request):
        seen.append(request.method)
        assert request.url.path == "/submit"
        return httpx.Response(303, headers={"Location": client.url["sso"] + "/auth/login"})

    mock_http(client, handler)
    with pytest.raises(ISpaceError, match="HTTP 303"):
        client.mis_post("/submit", None, {"answer": "yes"})
    assert seen == ["POST"] and not client.signed_in and not client.ready


def test_portal_mis_nested_tables_and_oa_expiry_retry(mock_http, monkeypatch):
    client = Portal()
    assert client._allowed_url("https://other.bnbu.edu.cn/path")
    assert not client._allowed_url("https://other.bnbu.edu.cn:8443/path")
    client.url = {"sso": "https://sso.test", "mis": "https://mis.test", "oa": "https://oa.test"}
    assert not client._allowed_url("https://other.bnbu.edu.cn/path")
    client.signed_in = True
    client.ready.update(("mis", "oa"))
    auth, requests = [], []

    def login():
        auth.append("sso")
        client.signed_in = True

    def handler(request):
        requests.append((request.url.host, request.url.path))
        if request.url.host == "mis.test":
            return httpx.Response(200, text="""
                <select id=semesterList><option selected value=1>Autumn</option></select>
                <table><tr><th>Course Code</th><th>Name</th><th>Time</th></tr>
                <tr><td>CS1</td><td>Intro <table><tr><td>inner</td></tr></table>Lab</td>
                <td>Monday<br>Tuesday</td></tr></table>
            """)
        assert request.url.host == "oa.test"
        if request.url.path.endswith("/wfinfo"):
            return httpx.Response(302, headers={"Location": "/services"})
        if not auth:
            return httpx.Response(302, headers={"Location": "https://sso.test/auth/login"})
        return httpx.Response(200, json={"datas": [{"typeName": "<b>Student</b>", "wfbeans": [
            {"id": 57, "name": "Leave Application"}]}]})

    mock_http(client, handler)
    monkeypatch.setattr(client, "_sso_login", login)
    monkeypatch.setattr(client, "_launch", auth.append)
    timetable = client.mis_timetable()
    course, = timetable["courses"]
    assert (timetable["semester"], course["code"], course["name"], course["times"]) == (
        "Autumn", "CS1", "Intro Lab", ["Monday", "Tuesday"])
    assert client.oa_services() == [{"category": "Student", "id": 57, "name": "Leave Application"}]
    assert auth == ["sso", "oa"] and [path for host, path in requests if host == "oa.test"] == [
        "/api/workflow/createreq/wfinfo", "/services", "/services"]


def test_web_cookie_generation_rejects_late_set_cookie(ispace, mock_http):
    both_old = Barrier(2, timeout=5)
    renewed = Event()
    logins = []

    def handler(request):
        if request.url.path == "/login/index.php":
            if request.method == "GET":
                assert "cookie" not in request.headers
                return httpx.Response(200, text='<input name=logintoken value=test>',
                                      headers={"Set-Cookie": "login_nonce=test; Path=/login"})
            assert request.headers["cookie"] == "login_nonce=test"
            number = len(logins) + 1
            logins.append(number)
            return dashboard(f"key-{number}", cookie=f"cookie-{number}")
        args = json.loads(request.content)[0]["args"]
        key = request.url.params["sesskey"]
        assert request.headers["cookie"] == f"MoodleSession=cookie-{key[-1]}"
        if key == "key-1":
            both_old.wait()
            if args["id"] == 1:
                return httpx.Response(403)
            assert renewed.wait(5)
            response = ajax_data({"id": 2})
            response.headers["Set-Cookie"] = "MoodleSession=stale; Path=/"
            return response
        renewed.set()
        return ajax_data({"id": args["id"]})

    mock_http(ispace, handler)
    ispace.ensure_web()
    ispace._read2_supported = True
    method = "core_course_get_contents"
    with ThreadPoolExecutor(max_workers=2) as pool:
        one, two = [pool.submit(ispace.ajax, method, {"id": i}) for i in (1, 2)]
        assert one.result() == {"id": 1}
        assert two.result() == {"id": 2}
    assert ispace.ajax(method, {"id": 3}) == {"id": 3}
    assert logins == [1, 2] and not ispace.http.cookies
    assert ispace.session_generation == 1 and ispace._read2_supported is None


def test_ws_token_single_login_and_generation_safe_retry(ispace, mock_http):
    start = Barrier(2, timeout=5)
    invalid = Barrier(2, timeout=5)
    renewed = Event()
    logins = []

    def handler(request):
        if request.url.path == "/login/token.php":
            token = f"token-{len(logins) + 1}"
            logins.append(token)
            return httpx.Response(200, json={"token": token})
        form = parse_qs(request.content.decode())
        if form["wstoken"] == ["token-1"]:
            invalid.wait()
            if form["courseid"] == ["2"]:
                assert renewed.wait(5)
            return httpx.Response(200, json={"exception": "invalid", "errorcode": "invalidtoken"})
        assert form["wstoken"] == ["token-2"]
        renewed.set()
        return httpx.Response(200, json={"course": form["courseid"][0]})

    def token():
        start.wait()
        return ispace.token()

    mock_http(ispace, handler)
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(token) for _ in range(2)]
        assert [call.result() for call in calls] == ["token-1", "token-1"]
        calls = [pool.submit(ispace.call, "core_course_get_contents", courseid=i) for i in (1, 2)]
        assert [call.result() for call in calls] == [{"course": "1"}, {"course": "2"}]
    assert logins == ["token-1", "token-2"]
    assert ispace.session_generation == 1 and ispace.token() == "token-2"


def test_get_html_follows_local_redirect_and_renews_on_login_redirect(ispace, mock_http):
    logins, visited = [], []

    def handler(request):
        path = request.url.path
        if path == "/login/index.php":
            if request.method == "GET":
                assert not request.url.query
                return login_form()
            logins.append(path)
            return dashboard("sess")
        visited.append(str(request.url))
        if path == "/start":
            return httpx.Response(302, headers={"Location": "/content?new=1", "Set-Cookie": "next=yes; Path=/content"})
        assert path == "/content" and dict(request.url.params) == {"new": "1"}
        assert "next=yes" in request.headers["cookie"]
        if len(logins) == 1:
            return httpx.Response(302, headers={"Location": "/login/index.php?from=content"})
        return httpx.Response(200, text="Course page")

    mock_http(ispace, handler)
    assert ispace.get_html("/start", old=2) == "Course page"
    assert visited == ["https://ispace.test/start?old=2", "https://ispace.test/content?new=1"] * 2
    assert len(logins) == 2


@pytest.mark.parametrize("status", [302, 307, 308])
def test_get_html_refuses_untrusted_or_unsupported_redirect(ispace, mock_http, status):
    ispace._web_ok, ispace._sesskey = True, "sess"
    location = "https://other.test/page" if status == 302 else "/content"

    def handler(request):
        assert request.url.path == "/start"
        return httpx.Response(status, headers={"Location": location})

    mock_http(ispace, handler)
    with pytest.raises(ISpaceError, match="untrusted origin" if status == 302 else f"HTTP {status}"):
        ispace.get_html("/start")
    assert ispace.session_generation == 0


@pytest.mark.parametrize("expired", [302, 401, 403, 200, "text/plain"])
def test_download_renews_expired_web_session(ispace, mock_http, tmp_path, expired):
    logins, downloads = [], []

    def handler(request):
        if request.url.path == "/login/index.php":
            if request.method == "GET":
                return login_form()
            logins.append(1)
            return dashboard("sess", cookie=f"session-{len(logins)}")
        assert request.url.path == "/pluginfile.php/CON.txt"
        downloads.append(request.headers["cookie"])
        if len(downloads) > 1:
            return httpx.Response(200, content=b"the file")
        if expired in (200, "text/plain"):
            return httpx.Response(200, text=login_form().text,
                                  headers={"Content-Type": expired if expired == "text/plain" else "text/html"})
        return httpx.Response(expired, headers={"Location": "/login/index.php"} if expired == 302 else {})

    mock_http(ispace, handler)
    result = ispace.download_file("https://ispace.test/pluginfile.php/CON.txt", str(tmp_path))
    assert Path(result["path"]).name == "_CON.txt"
    assert Path(result["path"]).read_bytes() == b"the file"
    assert downloads == ["MoodleSession=session-1", "MoodleSession=session-2"]
    assert len(logins) == 2 and ispace.session_generation == 1


@pytest.mark.parametrize(("name", "safe"), [("NUL", "_NUL"), ("CON.txt", "_CON.txt"), ("lpt³.log", "_lpt³.log")])
def test_shared_filename_sanitizer(name, safe):
    assert mail.safe_filename(name) == safe


@pytest.mark.parametrize(("markup", "expected_version", "reads"), [
    ('<div id="theme_boost-drawers-blocks"></div>', 2022041900, [2]),
    ('<div id="page" data-region="mainpage" class="drawers drag-container"></div>', 2022041900, [2]),
    ('<nav id="courseindex" class="courseindex"></nav>', 2022041900, [2]),
    ("", None, [0, 1]),
    ('<script>M.cfg.jsrev = 2024100700;</script><nav id="nav-drawer"></nav>', None, [0, 1]),
])
def test_dashboard_version_controls_first_notification_request(ispace, mock_http, markup, expected_version, reads):
    requested_reads = []

    def handler(request):
        if request.url.path == "/login/index.php":
            return login_form() if request.method == "GET" else dashboard("test-sesskey", markup)
        assert request.url.path == "/lib/ajax/service.php"
        call = json.loads(request.content)[0]
        if call["methodname"] == "core_webservice_get_site_info":
            return ajax_data({"userid": 7})
        assert call["methodname"] == "core_message_get_messages"
        requested_reads.append(call["args"]["read"])
        return ajax_data({"messages": []})

    mock_http(ispace, handler)
    assert notifications(ispace) == []
    assert ispace.moodle_version == expected_version
    assert requested_reads == reads


@pytest.mark.parametrize(("known_version", "expected_version"), [(None, 2022041900), (2024100700, 2024100700)])
def test_course_state_confirms_moodle_4(ispace, monkeypatch, known_version, expected_version):
    ispace.moodle_version = known_version

    def fetch(method, args):
        assert (method, args) == ("core_courseformat_get_state", {"courseid": 11})
        return '{"course": {"id": "11"}}'

    monkeypatch.setattr(ispace, "ajax", fetch)
    assert ispace._course_state(11) == {"course": {"id": "11"}}
    assert ispace.moodle_version == expected_version


def test_invalid_course_state_leaves_version_unknown(ispace, monkeypatch):
    monkeypatch.setattr(ispace, "ajax", lambda method, args: "[]")
    with pytest.raises(ISpaceError, match="invalid course state"):
        ispace._course_state(11)
    assert ispace.moodle_version is None


def test_web_session_renews_once_and_redacts_sesskey(ispace, mock_http):
    logins, ajax_keys = [], []

    def handler(request):
        if request.url.path == "/login/index.php":
            if request.method == "GET":
                return login_form()
            sesskey = f"secret-session-{len(logins) + 1}"
            logins.append(sesskey)
            return dashboard(sesskey)
        assert request.url.path == "/lib/ajax/service.php"
        sesskey = request.url.params["sesskey"]
        ajax_keys.append(sesskey)
        if len(ajax_keys) == 1:
            return httpx.Response(200, json=[{"error": True, "exception": {"errorcode": "invalidsesskey"}}])
        if len(ajax_keys) == 2:
            return ajax_data({"sesskey": sesskey, "url": f"/next?sesskey={sesskey}"})
        return httpx.Response(200, json=[{"error": True, "exception": {
            "errorcode": "other", "message": f"Request failed at /next?sesskey={sesskey}"}}])

    mock_http(ispace, handler)
    ispace.ensure_web()
    generation = ispace.session_generation
    method = "core_course_get_contents"
    assert ispace.ajax(method) == {"sesskey": "REDACTED", "url": "/next?sesskey=REDACTED"}
    assert ispace.session_generation == generation + 1
    assert logins == ajax_keys == ["secret-session-1", "secret-session-2"]
    with pytest.raises(ISpaceError, match="sesskey=REDACTED") as error:
        ispace.ajax(method)
    assert all(key not in str(error.value) for key in logins)
    assert ispace.session_generation == generation + 1


@pytest.mark.parametrize(("label", "status"), [
    ("尚未提交", "new"),
    ("草稿（未提交）", "draft"),
    ("已提交待評分", "submitted"),
])
def test_submission_status_reads_chinese_labels(ispace, monkeypatch, label, status):
    page = f"""
    <table>
      <tr><th>提交狀態：</th><td><div>{label}</div></td></tr>
      <tr><th>評分狀態</th><td>未評分</td></tr>
      <tr><th>最後修改</th><td>-</td></tr>
    </table>
    """
    monkeypatch.setattr(ispace, "get_html", lambda path, **params: page)
    result = ispace.submission_status(99)
    assert (result["status"], result["graded_status"], result["modified"]) == (status, "未評分", None)


@pytest.mark.parametrize("response", ["draft", "submitted", "new", "alert-danger", "felement ferror", "invalid-feedback"])
def test_upload_web_posts_statement_and_requires_confirmed_status(ispace, mock_http, tmp_path, response):
    form = assign_view(action="editsubmission").replace("</form>", """
        <input name=submissionstatement type=checkbox value=accepted>
        <input name=submissionstatement type=checkbox value=wrong disabled>
        </form>
    """)
    traffic = []

    def handler(request):
        if request.url.path == "/login/index.php":
            return login_form() if request.method == "GET" else dashboard("sess")
        assert request.headers["cookie"] == "MoodleSession=test-cookie"
        if request.url.path == "/repository/repository_ajax.php":
            traffic.append("upload")
            return httpx.Response(200, json={"id": 9001})
        if request.method == "POST":
            fields = parse_qs(request.content.decode())
            assert fields["submissionstatement"] == ["accepted"]
            assert fields["action"] == ["savesubmission"]
            traffic.append("save")
            if response not in ("draft", "submitted", "new"):
                bad_form = form.replace("</form>", f'<div class="{response}">Validation failed</div></form>')
                return httpx.Response(200, text=bad_form)
            return httpx.Response(303, headers={"Location": "/mod/assign/view.php?id=99"})
        if request.url.params.get("action") == "editsubmission":
            return httpx.Response(200, text=form)
        traffic.append("status")
        label = {"draft": "Draft (not submitted)", "submitted": "Submitted for grading",
                 "new": "No submissions have been made yet"}[response]
        return httpx.Response(200, text=f"<table><tr><th>Submission status<td>{label}</table>")

    mock_http(ispace, handler)
    path = tmp_path / "answer.txt"
    path.write_text("sample", encoding="utf-8")
    if response in ("draft", "submitted"):
        saved = ispace.upload_and_save_submission(99, [str(path)])
        assert saved["saved"] and saved["status"] == response
        assert ("Warning" in saved["note"]) == (response == "submitted")
    else:
        with pytest.raises(ISpaceError, match="still reports no submission" if response == "new" else "did not accept"):
            ispace.upload_and_save_submission(99, [str(path)])
    assert traffic == ["upload", "save"] + (["status"] if response in ("draft", "submitted", "new") else [])


def test_assignment_calendar_paginates_and_ignores_instance_ids(ispace, monkeypatch):
    ids = []

    def ajax(method, args):
        assert method == "core_calendar_get_action_events_by_timesort"
        ids.append(args["aftereventid"])
        if len(ids) == 1:
            return {"events": [{"id": i, "modulename": "assign", "instance": i, "eventtype": "due",
                                "timesort": i + 1000} for i in range(1, 51)]}
        assert args["aftereventid"] == 50
        return {"events": [
            {"id": 51, "modulename": "assign", "cmid": 2, "instance": 50, "timesort": 2000},
            {"id": 52, "component": "mod_assign", "instance": 52, "timesort": 3000,
             "url": "https://ispace.test/mod/assign/view.php?id=3"},
        ]}

    monkeypatch.setattr(ispace, "ajax", ajax)
    assert ispace._assign_dues_from_calendar() == {2: 2000, 3: 3000}
    assert ids == [0, 50]


def test_assignment_list_reports_requested_or_total_course_failure(ispace, monkeypatch):
    monkeypatch.setattr(ispace, "call", lambda *args, **kwargs: {})
    monkeypatch.setattr(ispace, "courses", lambda: [{"id": cid, "fullname": str(cid)} for cid in (11, 12)])
    monkeypatch.setattr(ispace, "_assign_dues_from_calendar", lambda: {})
    failed = {11, 12}
    monkeypatch.setattr(ispace, "_course_states_map", lambda ids: {
        cid: ISpaceError("Unavailable") if cid in failed else {"cm": []} for cid in ids})
    with pytest.raises(ISpaceError, match="11: Unavailable; 12: Unavailable"):
        ispace.assignments()
    failed.remove(12)
    assert ispace.assignments() == []
    with pytest.raises(ISpaceError, match="11: Unavailable"):
        ispace.assignments([11, 12])


def test_forum_includes_intro_and_nested_replies_with_authors(ispace, monkeypatch):
    forum = """
    <div id="intro"><div>Read the lab guide.</div><div>Bring your laptop.</div></div>
    <div id="discussion-list-1" data-cmid="50" data-name="Announcements">
      <a href="/mod/forum/discuss.php?d=41">Lab update</a>
    </div>
    """
    discussion = """
    <div data-region="post" data-post-id="101">
      <div data-region-content="forum-post-core">
        <header><h3 class="post-subject">Lab update</h3><a href="/user/view.php?id=17">Course Convenor</a></header>
        <div class="post-content-container"><div>Meet in Room 4.</div><div>Start at 10.</div></div>
      </div>
      <div class="replies">
        <div data-region="post" data-post-id="102">
          <div data-region-content="forum-post-core">
            <header><h3 class="post-subject">Re: Lab update</h3><div class="author">Lab Assistant</div></header>
            <div class="post-content-container"><div>Bring a cable.</div><div>Adapters are available.</div></div>
          </div>
        </div>
      </div>
    </div>
    """
    pages = {
        "/mod/forum/view.php": forum,
        "https://ispace.test/mod/forum/discuss.php?d=41": discussion,
    }
    monkeypatch.setattr(ispace, "get_html", lambda path, **params: pages[path])
    posts = ispace.forum_posts(50)
    assert [(p["id"], p["discussion"], p["title"], p["author"], p["text"]) for p in posts] == [
        (50, 0, "Announcements", None, "Read the lab guide.\nBring your laptop."),
        (101, 41, "Lab update", "Course Convenor", "Meet in Room 4.\nStart at 10."),
        (102, 41, "Re: Lab update", "Lab Assistant", "Bring a cable.\nAdapters are available."),
    ]


def test_course_page_keeps_nested_label_items_and_section_summary(ispace, monkeypatch):
    page = """
    <ul><li id="section-1" data-for="section" data-id="21">
      <div class="summary"><div>Week one.</div><div>Read chapter two.</div></div>
      <ul><li id="module-70">
        <div class="contentwithoutlink"><ul><li>Part A</li><li>Part B</li></ul><div>Due Friday.</div></div>
      </li></ul>
    </li></ul>
    """
    state = {"section": [{"id": "21", "number": 1, "title": "Reading"}],
             "cm": [{"id": "70", "module": "label", "name": "Homework", "timemodified": 100}]}
    monkeypatch.setattr(ispace, "_course_state", lambda cid: state)
    monkeypatch.setattr(ispace, "get_html", lambda path, **params: page)
    rows = ispace.course_page_texts(11, "Writing")
    assert [(r["kind"], r["id"], r["name"], r["text"], r["ts"]) for r in rows] == [
        ("section", 21, "Reading", "Week one.\nRead chapter two.", 0),
        ("label", 70, "Homework", "- Part A\n- Part B\nDue Friday.", 100),
    ]


def test_empty_web_fallback_is_a_successful_notice_scan(ispace, monkeypatch, tmp_path):
    monkeypatch.setenv("ISPACE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(ispace, "userid", lambda: 7)
    monkeypatch.setattr(ispace, "courses", lambda: [{"id": 11, "fullname": "Writing"}])
    state = {"cm": [{"id": str(i), "module": kind} for i, kind in enumerate(("forum", "label", "page"), 1)]}
    monkeypatch.setattr(ispace, "_course_states_map", lambda names: {11: state})
    page_reads = []

    def call(method, **kwargs):
        if method == "core_message_get_messages":
            return {"messages": []}
        assert method in {"mod_forum_get_forums_by_courses", "mod_label_get_labels_by_courses",
                          "mod_page_get_pages_by_courses"}
        error = ISpaceError("Web service is not available")
        error.errorcode = "servicenotavailable"
        raise error

    def get_html(path, **params):
        page_reads.append(path)
        return "<main></main>"

    def no_mail():
        raise MailNotConfigured("No test mailbox")

    monkeypatch.setattr(ispace, "call", call)
    monkeypatch.setattr(ispace, "get_html", get_html)
    monkeypatch.setattr(mail, "client", no_mail)
    preview = notices.new_notices(ispace, mark_seen=False)
    assert preview["notices"] == []
    marked = notices.mark_notices_seen(ispace)
    assert marked["ok"]
    for result in (preview, marked):
        for kind in ("announcement", "label", "page"):
            assert result["sources"][kind] == {"status": "ok", "first_run": True}
    assert set(page_reads) == {"/mod/forum/view.php", "/course/view.php", "/mod/page/view.php"}


def test_forum_intro_edits_beyond_preview_trigger_notices_and_watch(ispace, monkeypatch, tmp_path):
    monkeypatch.setenv("ISPACE_CONFIG_DIR", str(tmp_path))
    prefix = "The lab instructions. " * 20
    intro = [prefix + "Original"]
    monkeypatch.setattr(ispace, "userid", lambda: 7)
    monkeypatch.setattr(ispace, "courses", lambda: [{"id": 11, "fullname": "Writing"}])
    monkeypatch.setattr(ispace, "_course_states_map", lambda names: {11: {
        "cm": [{"id": "50", "module": "forum"}],
    }})

    def no_mail():
        raise MailNotConfigured("No test mailbox")

    def call(method, **kwargs):
        if method == "core_message_get_messages":
            return {"messages": []}
        error = ISpaceError("Unavailable")
        error.errorcode = "servicenotavailable"
        raise error

    def get_html(path, **params):
        if path == "/mod/forum/view.php":
            return f'<div id=intro>{intro[0]}</div><div data-cmid=50 data-name=Announcements></div>'
        return ""

    monkeypatch.setattr(mail, "client", no_mail)
    monkeypatch.setattr(ispace, "call", call)
    monkeypatch.setattr(ispace, "get_html", get_html)
    first, = textinfo.notice_source(ispace, "announcement", 0)[0]
    assert first["key"].startswith("intro:50:") and first["text"] == prefix[:300]
    assert notices.new_notices(ispace)["notices"] == []
    intro[0] = prefix + "Edited"
    edited, = notices.new_notices(ispace)["notices"]
    assert edited["key"] != first["key"] and edited["date"] is None
    intro[0] = prefix + "Edited again"
    assert notices.watch(ispace, once=True, out=lambda line: None, push=lambda *_: True) == [
        "(no date) announcement [Writing]: Announcements",
    ]
    assert notices.new_notices(ispace)["notices"] == []


def test_page_text_reads_body_boxes_and_link_tags_are_not_list_items(ispace, monkeypatch):
    monkeypatch.setattr(ispace, "get_html", lambda *args, **kwargs: """
        <div id=intro class="box generalbox">Intro.</div>
        <div class="box generalbox">First <link rel=stylesheet href=page.css>body.</div>
        <div class="generalbox box">Second body.</div>
    """)
    assert ispace.page_text(5)["text"] == "First body.\nSecond body."
    assert html_to_text('<link rel=stylesheet href=style.css>Heading<ul><li>Item</ul>') == "Heading\n- Item"


def test_html_elements_handle_omitted_end_tags_and_hidden_text():
    page = """<table><tr><th>Heading<td>A<tr><td>B<th>C</table>
        <p>First<script>omit()</script><style>omit{}</style><br>end<p>Second<div>Block</div>"""
    assert [row.inner_html for row in html_parse.extract_elements(page, "tr")] == [
        "<th>Heading<td>A", "<td>B<th>C",
    ]
    assert [cell.text for cell in html_parse.extract_elements(page, {"td", "th"})] == ["Heading", "A", "B", "C"]
    assert [p.text for p in html_parse.extract_elements(page, "p")] == ["First\nend", "Second"]


@pytest.mark.parametrize("failed_split", [None, 0, 1])
def test_notification_fallback_requires_both_read_states(ispace, monkeypatch, failed_split):
    ispace.moodle_version = 2024100700
    monkeypatch.setattr(ispace, "userid", lambda: 7)
    reads = []

    def fetch(method, **kwargs):
        read = kwargs["read"]
        reads.append(read)
        if read in (2, failed_split):
            raise ISpaceError(f"read={read} unavailable")
        return {"messages": [{"id": read, "timecreated": 100 + read}]}

    monkeypatch.setattr(ispace, "call", fetch)
    if failed_split is None:
        assert [row["id"] for row in notifications(ispace)] == [1, 0]
        assert ispace._read2_supported is False
    else:
        with pytest.raises(ISpaceError, match=f"read={failed_split}"):
            notifications(ispace)
        assert ispace._read2_supported is None
    assert reads == ([2, 0] if failed_split == 0 else [2, 0, 1])


def test_old_notification_response_cannot_change_new_session_capability(ispace, monkeypatch):
    ispace.moodle_version = 2024100700
    monkeypatch.setattr(ispace, "userid", lambda: 7)

    def fetch(method, **kwargs):
        assert kwargs["read"] == 2
        ispace._invalidate_web()
        return {"messages": []}

    monkeypatch.setattr(ispace, "call", fetch)
    assert notifications(ispace) == []
    assert ispace._read2_supported is None


def test_search_keeps_course_results_on_notification_error(ispace, monkeypatch):
    item = {"title": "Exam", "name": "Exam", "kind": "page", "text": "Friday", "date": "", "ts": 1}
    monkeypatch.setattr(textinfo, "announcements", lambda *args, **kwargs: [item])
    monkeypatch.setattr(textinfo, "course_text", lambda *args, **kwargs: [item])

    def notifications_error(c, limit, kind, max_chars):
        if kind == "notifications":
            raise ISpaceError("Notifications temporarily unavailable")
        return [item]

    monkeypatch.setattr(textinfo, "notifications", notifications_error)
    assert {row["source"] for row in textinfo.search_text(ispace)} == {"announcement", "page", "message"}


def test_evaluation_ranks_chinese_options_and_keeps_nested_titles():
    form = evaluation.parse_form("""
    <div class="te_info_title_a">Course/Section: <div>編譯原理</div>（一班）</div>
    <div class="te_part_title"><div>課堂內容</div>有條理嗎？</div>
    <label><input type="radio" name="rating" value="a">非常同意</label>
    <label><input type="radio" name="rating" value="b">非常不同意</label>
    <label><input type="radio" name="rating" value="c">無意見</label>
    """)
    assert form["course"] == "編譯原理 （一班）"
    plan = evaluation.build_plan(form)
    assert plan["answers"] == {"課堂內容 有條理嗎？": "非常同意"}
    assert plan["payload"]["rating"] == "a"
    assert plan["problems"] == []


def test_evaluation_line_breaks_explicit_labels_and_chinese_scale_variants():
    form = evaluation.parse_form("""
        <div class=te_part_title>English</div>
        <input type=radio name=en value=lo id=low>ignored text<label for=low>Disagree</label>
        <input type=radio name=en value=hi>Strongly<br>Agree
        <div class=te_part_title>Simplified</div>
        <input type=radio name=zh value=lo>无意见
        <input type=radio name=zh value=hi>非常同意
        <div class=te_part_title>Traditional</div>
        <input type=radio name=tw value=lo>很差
        <input type=radio name=tw value=hi>優秀
    """)
    assert [option["label"] for option in form["questions"][0]["options"]] == ["Disagree", "Strongly Agree"]
    assert evaluation.build_plan(form)["answers"] == {
        "English": "Strongly Agree", "Simplified": "非常同意", "Traditional": "優秀",
    }


@pytest.mark.parametrize("suffix", ["Z", "+0800"])
def test_iso8601_timestamp_fraction_and_timezone(ispace, suffix):
    stamp = f"2026-12-01T12:34:56.1234567{suffix}"
    expected_hour = 12 if suffix == "Z" else 4
    offset = "+00:00" if suffix == "Z" else "+08:00"
    assert normalize_iso8601(stamp) == f"2026-12-01T12:34:56.123456{offset}"
    assert normalize_iso8601("2026-12-01 12:34:56.1-0500") == "2026-12-01 12:34:56.100000-05:00"
    parsed = mail.parse_utc(stamp)
    assert (parsed.hour, parsed.microsecond) == (expected_hour, 123456)
    assert mail.parse_since(stamp) == f"2026-12-01T{expected_hour:02}:34:56"
    post = ispace._forum_post(f'<time datetime="{stamp}"></time>', "Body", 10, 20, "Title", "Course", "Forum", 0)
    assert post["ts"] == int(parsed.timestamp())
    assert ".123456" in post["timestamp"]


@pytest.mark.parametrize("answers", ["[1]", "123", '"English"'])
def test_cli_answers_rejects_other_json_types(answers, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["mis-evaluate", "Course", "--answers", answers])
    assert exc.value.code == 2
    assert "Expected a JSON object or null." in capsys.readouterr().err
    assert cli.build_parser().parse_args(["mis-evaluate", "Course", "--answers", "null"]).answers is None


def test_cli_reconfigures_redirected_text_streams_for_unicode(monkeypatch):
    monkeypatch.setattr(tools, "client", lambda: SimpleNamespace(courses=lambda: [{"fullname": "期末"}]))
    with io.TextIOWrapper(io.BytesIO(), encoding="cp1252") as out, \
            io.TextIOWrapper(io.BytesIO(), encoding="cp1252") as err, monkeypatch.context() as patch:
        patch.setattr(cli.sys, "stdout", out)
        patch.setattr(cli.sys, "stderr", err)
        cli.main(["list-courses"])
        out.flush()
        assert json.loads(out.buffer.getvalue().decode("utf-8")) == [{"fullname": "期末"}]
        assert err.encoding == "utf-8" and out.errors == err.errors == "replace"


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_notify_sanitizes_nul_and_protects_option_like_arguments(platform, monkeypatch):
    def run(cmd, *, env, **kwargs):
        if platform == "win32":
            assert (env["T"], env["B"]) == ("-title", "body")
        else:
            assert cmd[-3:] == ["--", "-title", "body"]
            assert cmd[0] == ("osascript" if platform == "darwin" else "notify-send")
        raise ValueError("process rejected argument")

    monkeypatch.setattr(notices.sys, "platform", platform)
    monkeypatch.setattr(notices.subprocess, "run", run)
    assert not notices.notify("-tit\x00le", "body\x00")


WBXML_HEADER = bytes.fromhex("03 01 6a 00")


@pytest.mark.parametrize(("body", "error"), [
    (b"\x45\xc3\x03ab", "Truncated WBXML opaque data"),
    (b"\x45", "Unclosed WBXML element"),
    (b"\x05\x01", "Unexpected WBXML end tag"),
    (b"", "Missing WBXML root element"),
])
def test_wbxml_rejects_nonempty_malformed_documents(body, error):
    with pytest.raises(ValueError, match=error):
        decode(WBXML_HEADER + body)


def test_eas_refuses_non_loopback_http(tmp_path):
    directory = tmp_path / "mail"
    with pytest.raises(MailError, match="must use HTTPS"):
        Eas("student@example.test", "test-password", host="http://mail.test", directory=directory)
    assert not directory.exists()


def test_eas_rolls_back_a_partially_applied_sync_page(mailbox):
    def add(sid, read):
        return E("AirSync:Add", E("AirSync:ServerId", value=sid),
                 E("AirSync:ApplicationData", E("Email:Read", value=read)))

    keys = []

    def handler(request):
        assert request.url.params["Cmd"] == "Sync"
        collection = decode(request.content).find("Collections").find("Collection")
        keys.append(collection.text("SyncKey"))
        commands = [add("first", "0"), add("second", "invalid" if len(keys) == 1 else "1")]
        response = E("AirSync:Sync", E("AirSync:Collections", E("AirSync:Collection",
                     E("AirSync:Status", value="1"), E("AirSync:SyncKey", value="new"),
                     E("AirSync:Commands", *commands))))
        return httpx.Response(200, content=encode(response))

    client = mailbox(handler)
    with client.db:
        client.db.execute(
            "INSERT INTO folders(id,parent,name,type,synckey,window) VALUES ('2','0','Inbox',2,'old',?)",
            (WINDOW_90D,),
        )
    with pytest.raises(ValueError, match="invalid"):
        client.sync_folder("2", max_age=0)
    assert client.db.execute("SELECT sid FROM messages").fetchall() == []
    assert client.db.execute("SELECT synckey FROM folders").fetchone() == ("old",)
    assert not client.db.in_transaction
    assert client.sync_folder("2", max_age=0)["synced"]
    assert keys == ["old", "old"]
    assert client.db.execute("SELECT sid, is_read FROM messages ORDER BY sid").fetchall() == [
        ("first", 0), ("second", 1),
    ]


def sync_response(key=None, *, more=False, sid=None):
    nodes = [E("AirSync:Status", value="1")]
    if key is not None:
        nodes.append(E("AirSync:SyncKey", value=key))
    if more:
        nodes.append(E("AirSync:MoreAvailable"))
    if sid:
        add = E("AirSync:Add", E("AirSync:ServerId", value=sid),
                E("AirSync:ApplicationData", E("Email:Read", value="0")))
        nodes.append(E("AirSync:Commands", add))
    return httpx.Response(200, content=encode(E("AirSync:Sync", E("AirSync:Collections",
                          E("AirSync:Collection", *nodes)))))


def test_mail_page_two_failure_preserves_progress_and_forces_retry(mailbox):
    keys = []

    def handler(request):
        coll = decode(request.content).find("Collections").find("Collection")
        keys.append(coll.text("SyncKey"))
        if len(keys) == 1:
            return sync_response("page-one", more=True, sid="first")
        if len(keys) == 2:
            return httpx.Response(500)
        return sync_response("page-two", sid="second")

    c = mailbox(handler)
    with c.db:
        c.db.execute("INSERT INTO folders (id,name,type,synckey,window,complete,synced_at) VALUES "
                     "('2','Inbox',2,'prior',?,1,100)", (WINDOW_ALL,))
    with pytest.raises(MailError, match="HTTP 500"):
        c.sync_folder("2", full=True, max_age=0)
    assert c.db.execute("SELECT synckey, window, complete, synced_at FROM folders").fetchone() == (
        "page-one", WINDOW_ALL, 0, 100)
    assert c.window_of("2") == ""
    assert c.db.execute("SELECT sid FROM messages").fetchall() == [("first",)]
    assert c.sync_folder("2", max_age=float("inf")) == {"window": WINDOW_ALL, "synced": True}
    assert c.db.execute("SELECT complete, synced_at FROM folders").fetchone()[0] == 1
    assert c.db.execute("SELECT synced_at FROM folders").fetchone()[0] > 100
    assert c.db.execute("SELECT sid FROM messages ORDER BY sid").fetchall() == [("first",), ("second",)]
    assert not c.sync_folder("2", max_age=float("inf"))["synced"]
    assert keys == ["prior", "page-one", "page-one"]


@pytest.mark.parametrize("bad", ["empty", "missing", "blank"])
def test_initial_sync_requires_response_with_key(mailbox, bad):
    requests = []

    def handler(request):
        requests.append(request)
        assert len(requests) == 1  # An empty key-zero response may not loop.
        if bad == "empty":
            return httpx.Response(200)
        return sync_response(" " if bad == "blank" else None, sid="unsaved")

    c = mailbox(handler)
    with c.db:
        c.db.execute("INSERT INTO folders(id,name,type) VALUES ('2','Inbox',2)")
    with pytest.raises(MailError, match="empty response" if bad == "empty" else "SyncKey"):
        c.sync_folder("2")
    assert c.db.execute("SELECT synckey, complete FROM folders").fetchone() == ("0", 0)
    assert not c.db.execute("SELECT sid FROM messages").fetchall()


def test_folder_sync_requires_key_before_replacing_cache(mailbox):
    root = E("FolderHierarchy:FolderSync", E("FolderHierarchy:Status", value="1"),
             E("FolderHierarchy:Changes"))
    c = mailbox(lambda request: httpx.Response(200, content=encode(root)))
    with c.db:
        c.db.execute("INSERT INTO folders(id,name,type) VALUES ('2','Inbox',2)")
    with pytest.raises(MailError, match="FolderSync returned no SyncKey"):
        c.folders(refresh=True)
    assert c.db.execute("SELECT id FROM folders").fetchall() == [("2",)]
    assert c._meta("folder_key") is None


def test_mail_sync_unlock_failure_closes_handle(mailbox, monkeypatch):
    c = mailbox(lambda request: pytest.fail("unexpected network request"))
    opened = []

    def broken_unlock(fh):
        opened.append(fh)
        raise OSError("unlock failed")

    with monkeypatch.context() as patch:
        patch.setattr("portal_mcp.mail.eas._unlock_file", broken_unlock)
        with pytest.raises(OSError, match="unlock failed"):
            with c.locked_account_cache():
                pass
    assert opened[0].closed and c._lock_fh is None and c._lock_depth == 0
    with c.locked_account_cache():
        assert c._lock_depth == 1


@pytest.mark.parametrize(("payload", "error"), [
    (WBXML_HEADER, "incomplete or invalid ActiveSync response"),
    (encode(E("AirSync:Sync")), "unexpected response"),
    (encode(E("ComposeMail:SendMail")), "status missing"),
])
def test_eas_rejects_malformed_sendmail_response(mailbox, payload, error):
    def handler(request):
        assert request.url.params["Cmd"] == "SendMail"
        return httpx.Response(200, content=payload)

    with pytest.raises(MailError, match=error):
        mailbox(handler).send_mime(b"Subject: Test\r\n\r\nHello")


def test_send_preview_sends_exact_mime_once_despite_attachment_change(mailbox, monkeypatch, tmp_path):
    sent = []

    def handler(request):
        assert request.url.params["Cmd"] == "SendMail"
        sent.append(decode(request.content).find("Mime").value)
        return httpx.Response(200)

    monkeypatch.setattr(mail, "_client", mailbox(handler))
    monkeypatch.setattr(mail, "_previews", {})
    path = tmp_path / "report.txt"
    path.write_bytes(b"approved content")
    preview = mail.mail_send(to="teacher@example.test", subject="Report", body="See attached.",
                             attachments=[str(path)])
    preview_id = preview["preview_id"]
    approved_mime = mail._previews[preview_id].mime
    assert sent == []
    path.write_bytes(b"changed after approval")
    assert mail.mail_send(preview_id=preview_id, confirm=True)["sent"]
    with pytest.raises(MailError, match="already used"):
        mail.mail_send(preview_id=preview_id, confirm=True)
    assert sent == [approved_mime]
    attachment, = mail.parse_mime(sent[0]).iter_attachments()
    assert attachment.get_payload(decode=True) == b"approved content"


@pytest.mark.parametrize(("failure", "message"), [
    ("mismatch", "subject differs"), ("expiry", "expired"), ("wrong-account", "different mailbox"),
])
def test_send_preview_rejects_mismatch_expiry_and_other_account(monkeypatch, failure, message):
    sent = []
    account = SimpleNamespace(user="student@example.test", host="https://mail.test", send_mime=sent.append)
    monkeypatch.setattr(mail, "_client", account)
    monkeypatch.setattr(mail, "_previews", {})
    if failure == "expiry":
        monkeypatch.setattr(mail, "_PREVIEW_TTL", 0)
    preview = mail.mail_send(to="teacher@example.test", subject="Report")
    if failure == "wrong-account":
        monkeypatch.setattr(mail, "_client", SimpleNamespace(
            user="other@example.test", host=account.host, send_mime=sent.append))
    options = {"subject": "Other"} if failure == "mismatch" else {}
    with pytest.raises(MailError, match=message):
        mail.mail_send(preview_id=preview["preview_id"], confirm=True, **options)
    assert sent == []


def test_outbox_claim_is_exclusive_and_release_makes_it_retryable(monkeypatch, tmp_path):
    monkeypatch.setenv("ISPACE_CONFIG_DIR", str(tmp_path))
    scope, now = "ispace:https://ispace.test:7", 1000
    notice_state.process(scope, "announcement", [{"key": "post:2:3", "ts": now, "title": "Lab"}], now,
                         desktop=True)
    pending = notice_state.pending([scope])
    assert len(pending) == 1
    barrier = Barrier(2, timeout=5)

    def claim():
        barrier.wait()
        return notice_state.claim_pending([scope], now=now, lease_seconds=60)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(claim), pool.submit(claim)
        assert sorted([first.result(), second.result()]) == [[], pending]
    assert notice_state.claim_pending([scope], now=now + 1) == []
    notice_state.release([pending[0][0]], claimed_until=now + 60)
    assert notice_state.claim_pending([scope], now=now + 2) == pending

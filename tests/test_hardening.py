"""Regression tests for the portal, mail, and reminder hardening."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Barrier

import httpx
import pytest

from portal_mcp import evaluation, notice_state, notices, sm2
from portal_mcp.client import ISpace, ISpaceError
from portal_mcp.mail import tools as mail
from portal_mcp.mail.eas import WINDOW_90D, Eas, MailError, MailNotConfigured
from portal_mcp.mail.wbxml import E, decode, encode
from portal_mcp.portal import APPS, Portal
from portal_mcp.textinfo import notifications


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
            http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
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


def dashboard(sesskey, markup=""):
    return httpx.Response(200, text=f'<script>M.cfg = {{"sesskey": "{sesskey}"}};</script>{markup}',
                          headers={"Set-Cookie": "MoodleSession=test-cookie; Path=/"})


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

    def open_with_competing_writer(path, mode):
        if path == original:
            original.write_bytes(b"existing file")
        return open(path, mode)

    mock_http(ispace, handler)
    ispace._web_ok, ispace._sesskey = True, "test-sesskey"
    monkeypatch.setattr("portal_mcp.client.open", open_with_competing_writer, raising=False)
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

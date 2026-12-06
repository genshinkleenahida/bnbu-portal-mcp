from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from portal_mcp import client, tools
from portal_mcp.client import ISpace, ISpaceError
from portal_mcp.portal import Portal
from conftest import LOG, SEC_A


def test_single_course_requires_a_selector(site):
    for selector in ("", "   "):
        with pytest.raises(ISpaceError, match="Choose a course"):
            tools.mis_evaluate(selector)
    assert LOG["submitted"] == []


def test_evaluation_buttons_belong_to_their_own_row(site, monkeypatch):
    portal = tools.portal()
    original = portal.mis_get

    def get(path, params=None):
        html = original(path, params)
        return '<button>Back</button>' + html if path.endswith("/section.do") else html

    monkeypatch.setattr(portal, "mis_get", get)
    rows = portal.mis_evaluations()
    assert [(r["status"], r["section_id"]) for r in rows] == [("pending", SEC_A), ("evaluated", None)]


def test_post_accepted_but_evaluation_still_pending(site, monkeypatch):
    monkeypatch.setattr(tools.portal(), "mis_post", lambda *a: None)
    result = tools.mis_evaluate("Compilers")
    assert not result["results"][0]["submitted"] and result["results"][0]["problems"]
    assert result["still_pending"] == 1


def test_incomplete_ispace_credentials_do_not_select_another_account(monkeypatch):
    monkeypatch.setenv("ISPACE_USERNAME", "student")
    monkeypatch.delenv("ISPACE_PASSWORD", raising=False)
    with pytest.raises(ISpaceError, match="both"):
        client.get_credentials()


def test_leave_detail_requires_an_exact_numeric_id():
    with pytest.raises(ISpaceError, match="request_id"):
        Portal().leave_detail("12 or 34")


@pytest.mark.parametrize("setting", ["ISPACE_URL", "ISPACE_SSO_URL", "ISPACE_MIS_URL", "ISPACE_OA_URL"])
def test_service_requires_tls_before_connecting(monkeypatch, setting):
    monkeypatch.setenv(setting, "http://campus.example")
    with pytest.raises(ISpaceError, match="HTTPS"):
        (ISpace if setting == "ISPACE_URL" else Portal)()


def test_invalid_sso_reply_stops_before_login(site):
    p = Portal()
    p.http.close()
    def reply(request):
        assert request.method == "GET"
        return httpx.Response(200, json={"data": None})
    with httpx.Client(transport=httpx.MockTransport(reply)) as p.http:
        with pytest.raises(ISpaceError, match="public key"):
            p._sso_login()
    assert not p.signed_in


def test_service_accepts_local_fixtures():
    assert client.service_url("http://[::1]:8031/") == "http://[::1]:8031"


def test_auth_redirect_scope(monkeypatch):
    monkeypatch.setenv("ISPACE_URL", "https://ispace.example")
    c = ISpace()
    try:
        c._check_site(httpx.Request("GET", "https://ispace.example/files"))
        with pytest.raises(ISpaceError):
            c._check_site(httpx.Request("GET", "https://other.example/files"))
    finally:
        c.http.close()
    # An ordinary SSO redirect can switch sites. A redirect that repeats the POST cannot.
    response = httpx.Response(307, request=httpx.Request("POST", "https://sso.example/login"),
                              headers={"Location": "https://portal.example/home"})
    with pytest.raises(ISpaceError):
        Portal._check_redirect(response)


@pytest.mark.parametrize("is_error", [False, True], ids=["json-course-material", "moodle-error"])
def test_download_json_course_material(tmp_path, monkeypatch, is_error):
    monkeypatch.setenv("ISPACE_URL", "https://ispace.example")
    monkeypatch.setenv("ISPACE_TOKEN", "fixture-token")
    c = ISpace()
    c.http.close()
    data = {"errorcode": "filenotfound", "exception": "moodle_exception"} if is_error else {"assignment": "week 1"}
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data))) as c.http:
        if is_error:
            with pytest.raises(ISpaceError):
                c.download_file("https://ispace.example/files/demo.json", str(tmp_path))
            assert not list(tmp_path.iterdir())
        else:
            result = c.download_file("https://ispace.example/files/demo.json", str(tmp_path))
            assert result["bytes"] == (tmp_path / "demo.json").stat().st_size > 0


def test_downloads_with_the_same_name_keep_both_results(tmp_path):
    def save(data):
        with client.new_download(tmp_path, "notes.pdf") as (target, stream):
            stream.write(data)
        return target

    with ThreadPoolExecutor(max_workers=2) as pool:
        files = list(pool.map(save, [b"first", b"second"]))
    assert len(set(files)) == 2 and [f.read_bytes() for f in files] == [b"first", b"second"]

    with pytest.raises(OSError):
        with client.new_download(tmp_path, "notes.pdf") as (failed, stream):
            stream.write(b"incomplete")
            raise OSError("Write failed")
    assert not failed.exists()
    assert [f.read_bytes() for f in files] == [b"first", b"second"]


def test_cli_keeps_json_readable_on_a_legacy_output_encoding(monkeypatch):
    import io
    import json
    from portal_mcp import cli

    buffer = io.BytesIO()
    with io.TextIOWrapper(buffer, encoding="cp1252", write_through=True) as output:
        monkeypatch.setattr("sys.stdout", output)
        cli._print_json({"title": "期末📚"})
        assert json.loads(buffer.getvalue().decode("cp1252")) == {"title": "期末📚"}

import json

import pytest

from portal_mcp import cli, client, evaluation, notices, sm2, tools
from portal_mcp.client import ISpaceError
from portal_mcp.server import build
from conftest import EVAL, LOG, NOW, PUB_HEX, PW, SEC_A, SESSKEY, STATE, TOKEN, decrypt, question


def test_sm2_roundtrip_and_sm3_vector():
    assert sm2.sm3(b"abc").hex() == "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0"
    assert decrypt(sm2.encrypt(PUB_HEX, "pässword".encode())) == "pässword"


def test_html_to_text_and_time():
    assert client.html_to_text("<p>Hi&nbsp;<b>there</b></p><script>x()</script><ul><li>a</li><li>b</li></ul>").replace("-", "").split() == ["Hi", "there", "a", "b"]
    assert client.fmt_time(0) is None and client.fmt_time(NOW).endswith("UTC+8")


def test_courses_assignments_and_token_never_leaks(site):
    assert tools.list_courses()[0]["fullname"] == "Course One"
    assert tools.list_assignments()[0]["name"] == "Essay"
    assert STATE["logged_in"] and LOG["calls"] == []  # web session, not the mobile webservice
    info = tools.site_info()
    assert info["fullname"] == "Test Student" and info["auth"] == "web"
    with pytest.raises(ISpaceError) as e:
        tools.client().call("no_such_function")
    assert TOKEN not in str(e.value) and PW not in str(e.value) and SESSKEY not in str(e.value)


def test_bad_password_message_has_no_secret(site, monkeypatch):
    monkeypatch.setenv("ISPACE_PASSWORD", "wrong-pw-123")
    with pytest.raises(ISpaceError) as e:
        tools.list_courses()
    assert "wrong-pw-123" not in str(e.value)


def test_search_text_finds_exam_notices_in_english_and_chinese(site):
    hits = tools.search_text()
    assert {h["source"] for h in hits} == {"announcement", "label"}
    assert any("16:00" in s for h in hits for s in h["snippets"])
    assert tools.search_text(keywords=["nomatch"]) == []


def test_new_notices_first_run_then_nothing_new(site):
    first = tools.new_notices(mark_seen=False)
    assert first["first_run"] and len(first["notices"]) == 3  # announcement, label, notification
    tools.new_notices()
    again = tools.new_notices()
    assert not again["first_run"] and again["notices"] == []


def test_watch_once_pushes_one_summary(site):
    pushed, out = [], []
    lines = notices.watch(tools.client(), once=True, out=out.append, push=lambda t, b: pushed.append(b))
    assert len(lines) == 3 and len(pushed) == 1
    assert notices.watch(tools.client(), once=True, out=out.append, push=lambda t, b: pushed.append(b)) == []


def test_notify_never_raises(monkeypatch):
    monkeypatch.setattr(notices.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
    assert notices.notify("t", "b") is False


def test_write_tools_save_and_submit(site, tmp_path):
    listed = {t.name: t for t in build()._tool_manager.list_tools()}
    assert {"upload_and_save_submission", "submit_for_grading", "mis_evaluate", "mis_evaluate_all", "list_courses"} <= set(listed)
    params = listed["upload_and_save_submission"].parameters["properties"]
    assert params["file_paths"]["type"] == "array" and params["file_paths"]["items"]["type"] == "string"
    assert "confirm" not in params and "file_path" not in params
    assert tools.submit_for_grading(99)["submitted"]
    assert LOG["saved"] == [{"fn": "web_submit_for_grading", "itemid": None}]
    a, b = tmp_path / "a.txt", tmp_path / "b.pdf"
    a.write_text("x")
    b.write_bytes(b"y")
    LOG["saved"].clear()
    LOG["uploads"].clear()
    res = tools.upload_and_save_submission(99, [str(a), str(b)])
    assert res["saved"] and res["files"] == ["a.txt", "b.pdf"]
    assert [u["files"] for u in LOG["uploads"]] == [["a.txt"], ["b.pdf"]]
    assert {u["itemid"] for u in LOG["uploads"]} == {LOG["uploads"][0]["itemid"]}
    assert LOG["saved"] == [{"fn": "web_save_submission", "itemid": LOG["uploads"][0]["itemid"]}]
    uploaded = len(LOG["uploads"])
    with pytest.raises(ISpaceError):
        tools.upload_and_save_submission(99, [str(a), str(tmp_path / "missing")])
    assert len(LOG["uploads"]) == uploaded


def test_mis_evaluations_list_and_closed_is_empty(site):
    ev = tools.mis_evaluations()
    assert [(e["course"], e["status"]) for e in ev] == [("Compilers (1003)", "pending"), ("Done (1001)", "evaluated")]
    EVAL["open"] = False
    assert tools.mis_evaluations() == []


def test_evaluation_picks_best_by_label_not_by_position():
    form = evaluation.parse_form(question(SEC_A))
    plan = evaluation.build_plan(form)
    assert plan["answers"]["Teaching is good"] == "Strongly Agree"
    assert plan["answers"]["Overall"] == "Very good"
    assert plan["answers"]["Before taking this course, my interest in it was:"] == "Very strong"
    assert plan["answers"]["Please estimate the percentage of classes you attended for this course:"] == "76-100%"
    assert plan["answers"]["The main medium of instruction used in the lectures is:"] is None
    assert plan["problems"] == [
        "Cannot rank the options of: The main medium of instruction used in the lectures is: "
        "(options: Cantonese, English, Putonghua, French, German, Others)"
    ]
    filled = evaluation.build_plan(form, answers={"medium of instruction": "English"})
    assert filled["answers"]["The main medium of instruction used in the lectures is:"] == "English" and not filled["problems"]
    assert evaluation.build_plan(form, answers={"medium of instruction": "Putonghua"})["answers"][
        "The main medium of instruction used in the lectures is:"] == "Putonghua"
    assert evaluation.build_plan(form, answers={"medium of instruction": "Latin"})["problems"]
    odd = {"questions": [{"name": "q", "text": "How?", "options": [{"value": "1", "label": "Never"}]}], "texts": []}
    assert evaluation.build_plan(odd)["problems"] and evaluation.build_plan({"questions": [], "texts": []})["problems"]


def test_evaluate_submits(site):
    blocked = tools.mis_evaluate("Compilers")
    assert not blocked["results"][0]["submitted"] and LOG["submitted"] == []
    res = tools.mis_evaluate("Compilers", answers={"medium of instruction": "English"})
    assert res["results"][0]["submitted"] and res["still_pending"] == 1
    sec, form = LOG["submitted"][0]
    assert sec == SEC_A and form["q1"] == "q11" and form["q3"] == "q35" and form["q4"] == "q44" and form["q5"] == "q54"
    assert form["Submit"] == "submit"
    assert tools.mis_evaluate_all(answers={"medium of instruction": "English"})["results"][0]["submitted"] and len(LOG["submitted"]) == 2


def test_ispace_token_keeps_webservice_path(site, monkeypatch, tmp_path):
    monkeypatch.setenv("ISPACE_TOKEN", TOKEN)
    from portal_mcp import tools as toolmod
    toolmod._client = None
    path = tmp_path / "report.txt"
    path.write_text("report", encoding="utf-8")
    saved = tools.upload_and_save_submission(99, [str(path)])
    assert saved["saved"] and saved["status"] == "draft"
    assert tools.submit_for_grading(99)["submitted"]
    assert tools.submission_status(99)["status"] == "submitted"
    assert [row["fn"] for row in LOG["saved"]] == ["mod_assign_save_submission", "mod_assign_submit_for_grading"]
    assert tools.site_info()["auth"] == "token"
    assert STATE["logged_in"] is False


def test_cli_commands_follow_tools(site, capsys, tmp_path):  # noqa
    cli.main(["search-text", "--keywords", "Midterm"])
    assert json.loads(capsys.readouterr().out)[0]["snippets"]
    cli.main(["mis-evaluations"])
    assert len(json.loads(capsys.readouterr().out)) == 2
    cli.main(["submit-for-grading", "99"])
    assert json.loads(capsys.readouterr().out)["submitted"]
    a, b = tmp_path / "a.txt", tmp_path / "b.docx"
    a.write_text("x")
    b.write_text("y")
    cli.main(["upload-and-save-submission", "99", str(a), str(b)])
    assert json.loads(capsys.readouterr().out)["files"] == ["a.txt", "b.docx"]
    cli.main(["mis-evaluate", "Compilers", "--answers", '{"medium of instruction": "English"}'])
    assert json.loads(capsys.readouterr().out)["results"][0]["submitted"]


def test_credentials_env_first_then_keychain_login_logout(site, monkeypatch, capsys):
    import keyring
    from keyring.backend import KeyringBackend

    class Mem(KeyringBackend):
        priority = 1
        store: dict = {}
        get_password = lambda self, s, k: self.store.get((s, k))
        set_password = lambda self, s, k, v: self.store.__setitem__((s, k), v)
        delete_password = lambda self, s, k: self.store.pop((s, k))

    keyring.set_keyring(Mem())
    monkeypatch.delenv("ISPACE_USERNAME")
    monkeypatch.delenv("ISPACE_PASSWORD")
    with pytest.raises(ISpaceError):
        client.get_credentials()
    monkeypatch.setattr("builtins.input", lambda *_: "u1")
    monkeypatch.setattr("getpass.getpass", lambda *_: PW)
    cli.main(["login"])
    assert Mem.store == {("ispace-mcp", "username"): "u1", ("ispace-mcp", "password"): PW}
    assert PW not in capsys.readouterr().out and client.get_credentials() == ("u1", PW)
    monkeypatch.setenv("ISPACE_USERNAME", "env-user")
    monkeypatch.setenv("ISPACE_PASSWORD", "env-pw")
    assert client.get_credentials() == ("env-user", "env-pw")
    cli.main(["logout"])
    assert Mem.store == {}

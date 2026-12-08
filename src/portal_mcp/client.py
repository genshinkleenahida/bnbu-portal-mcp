"""iSpace (Moodle) client: web-session auth (form login) as primary; optional wstoken if set.

Never exposes the token or password. School-mail code uses config_dir() from this module and does not
share this session. Account-scoped reminders still read site_url, userid(), moodle_version and
session_generation (the last one moves only when a webservice token is renewed).
"""
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse

import httpx

TZ = timezone(timedelta(hours=8))  # BNBU is UTC+8 all year


class ISpaceError(Exception):
    """A clean, token-free error message."""


def base_url() -> str:
    return os.environ.get("ISPACE_URL", "https://ispace.bnbu.edu.cn").rstrip("/")


def config_dir() -> Path:
    if os.environ.get("ISPACE_CONFIG_DIR"):
        return Path(os.environ["ISPACE_CONFIG_DIR"]).expanduser()
    if sys.platform == "win32":
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return root / "portal-mcp"


def save_private(path: Path, obj) -> None:
    """Write JSON with mode 0600 (on Windows the file inherits your profile's permissions)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


KEYRING_SERVICE = "ispace-mcp"  # entries: "username" and "password"


def get_credentials() -> tuple[str, str]:
    """ISPACE_USERNAME / ISPACE_PASSWORD first, then the OS keychain (saved by `portal-mcp login`)."""
    u, p = os.environ.get("ISPACE_USERNAME"), os.environ.get("ISPACE_PASSWORD")
    if not (u and p):
        try:
            import keyring
            u, p = (keyring.get_password(KEYRING_SERVICE, k) for k in ("username", "password"))
        except Exception:  # no keychain backend (e.g. headless Linux), locked, ...
            u = p = None
    if not (u and p):
        raise ISpaceError("No credentials. Run `portal-mcp login`, or set ISPACE_USERNAME and ISPACE_PASSWORD.")
    return u, p


def redact(obj, token: str = ""):
    if isinstance(obj, str):
        s = re.sub(r"([?&;]token=)[^&\s\"'<>]+", r"\1REDACTED", obj)
        s = re.sub(r"([?&;]wstoken=)[^&\s\"'<>]+", r"\1REDACTED", s)
        s = re.sub(r"(MoodleSession=)[^;\s\"'<>]+", r"\1REDACTED", s)
        return s.replace(token, "REDACTED") if token else s
    if isinstance(obj, list):
        return [redact(x, token) for x in obj]
    if isinstance(obj, dict):
        return {k: redact(v, token) for k, v in obj.items()}
    return obj


def fmt_time(ts) -> str | None:
    return datetime.fromtimestamp(int(ts), TZ).strftime("%Y-%m-%d %H:%M (%a) UTC+8") if ts else None


def html_to_text(s) -> str:
    """HTML to readable plain text."""
    s = re.sub(r"(?is)<(script|style).*?</\1>", "", s or "")
    s = re.sub(r"(?i)<li[^>]*>", "\n- ", s)
    s = re.sub(r"(?i)</?(p|div|br|tr|h\d|ul|ol|table|blockquote)\b[^>]*>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    return re.sub(r"\n\s*", "\n", re.sub(r"[^\S\n]+", " ", s)).strip()


def _flatten(params: dict, prefix: str = "") -> dict:
    """Moodle array encoding: name[0]=..., name[key]=..."""
    out = {}
    for k, v in params.items():
        key = f"{prefix}[{k}]" if prefix else k
        if isinstance(v, (list, tuple)):
            v = dict(enumerate(v))
        if isinstance(v, dict):
            out.update(_flatten(v, key))
        else:
            out[key] = str(int(v)) if isinstance(v, bool) else str(v)
    return out


def _method_missing(exc: ISpaceError) -> bool:
    """True when this function is not offered on the AJAX service (not a transient outage)."""
    return getattr(exc, "errorcode", "") in {"accessexception", "servicenotavailable"}


def _strip_tags(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", s or ""))).strip()


def _course_rows(rows) -> list[dict]:
    return [{"id": int(c["id"]), "shortname": c.get("shortname"), "fullname": c.get("fullname"),
             "progress": c.get("progress")} for c in rows]


def _assignment_rows(payload: dict) -> list[dict]:
    return [{"assignid": a["id"], "course": c.get("fullname"), "name": a.get("name"),
             "due": fmt_time(a.get("duedate")), "due_ts": a.get("duedate") or 0,
             "intro": html_to_text(a.get("intro")),
             "attachments": [{"filename": f.get("filename"), "fileurl": f.get("fileurl")}
                             for f in a.get("introattachments", [])]}
            for c in payload.get("courses", []) for a in c.get("assignments", [])]


def _submission_row(assignid: int, payload: dict) -> dict:
    last = payload.get("lastattempt") or {}
    sub = last.get("submission") or {}
    files = [{"filename": f.get("filename"), "filesize": f.get("filesize")}
             for p in sub.get("plugins") or [] for fa in p.get("fileareas") or [] for f in fa.get("files") or []]
    return {"assignid": int(assignid), "status": sub.get("status"), "modified": fmt_time(sub.get("timemodified")),
            "graded_status": last.get("gradingstatus"), "can_edit": last.get("canedit"),
            "locked": last.get("locked"), "files": files,
            "grade": ((payload.get("feedback") or {}).get("grade") or {}).get("grade")}


class ISpace:
    """Moodle client. Prefers a browser-equivalent web session (form login + sesskey AJAX / HTML).

    If ISPACE_TOKEN is set, or this client already holds a webservice token, WS REST is used instead.
    moodle_mobile_app is closed at BNBU, so a fresh client does not request a mobile token.
    """

    def __init__(self) -> None:
        self.http = httpx.Client(timeout=60, follow_redirects=True)
        self.site_url = base_url()
        self.session_generation = 0
        self.moodle_version = None
        self._token: str | None = None
        self._uid: int | None = None
        self._sesskey: str | None = None
        self._web_ok = False
        self._fullname: str | None = None

    def _ws_mode(self) -> bool:
        return bool(os.environ.get("ISPACE_TOKEN") or self._token)

    # ---- auth ----
    def ensure_web(self) -> None:
        if self._web_ok and self._sesskey:
            return
        self._web_login()

    def _web_login(self) -> None:
        """Moodle login/index.php form (not BNBU SSO SPA). Sets MoodleSession + sesskey."""
        user, pw = get_credentials()
        try:
            page = self.http.get(f"{self.site_url}/login/index.php")
            m = re.search(r'name="logintoken"\s+value="([^"]+)"', page.text)
            if not m:
                raise ISpaceError("iSpace login page has no logintoken (unexpected HTML).")
            r = self.http.post(f"{self.site_url}/login/index.php", data={
                "username": user, "password": pw, "logintoken": m.group(1), "anchor": ""})
        except httpx.HTTPError as e:
            raise ISpaceError(f"Could not log in to iSpace ({type(e).__name__}).") from None
        if "MoodleSession" not in self.http.cookies:
            raise ISpaceError("iSpace login failed: no session cookie (check username/password).")
        if "/login/index.php" in str(r.url) and 'name="logintoken"' in r.text:
            raise ISpaceError("iSpace login failed: invalid credentials.")
        self._sesskey = self._extract_sesskey(r.text)
        page_text = r.text
        if not self._sesskey:
            try:
                dash = self.http.get(f"{self.site_url}/my/")
                self._sesskey = self._extract_sesskey(dash.text)
                page_text = dash.text
            except httpx.HTTPError:
                page_text = r.text
        if not self._sesskey:
            raise ISpaceError("iSpace login ok but no sesskey found on the dashboard.")
        name = re.search(r'"fullname"\s*:\s*"([^"]+)"', page_text)
        if name and not self._fullname:
            self._fullname = html.unescape(name.group(1))
        self._web_ok = True

    @staticmethod
    def _extract_sesskey(text: str) -> str | None:
        m = re.search(r'"sesskey"\s*:\s*"([^"]+)"', text) or re.search(r'name="sesskey"[^>]*value="([^"]+)"', text)
        return m.group(1) if m else None

    def _login(self) -> str:
        """Optional mobile/WS token via login/token.php. Used only on the webservice path."""
        user, pw = get_credentials()
        try:
            d = self.http.post(f"{self.site_url}/login/token.php",
                               data={"username": user, "password": pw, "service": "moodle_mobile_app"}).json()
        except (httpx.HTTPError, ValueError) as e:
            raise ISpaceError(f"Could not log in to iSpace ({type(e).__name__}).") from None
        if not isinstance(d, dict):
            raise ISpaceError("iSpace login returned an invalid response.")
        if not isinstance(d.get("token"), str) or not d["token"]:
            raise ISpaceError("iSpace login failed: " + redact(str(d.get("error", "unknown error")), pw))
        return d["token"]

    def token(self) -> str:
        if not self._token:
            self._token = os.environ.get("ISPACE_TOKEN") or self._login()
        return self._token

    # ---- transport ----
    def ajax(self, method: str, args: dict | None = None):
        """Call Moodle lib/ajax/service.php with the web sesskey."""
        self.ensure_web()
        payload = [{"index": 0, "methodname": method, "args": args or {}}]
        try:
            r = self.http.post(f"{self.site_url}/lib/ajax/service.php",
                               params={"sesskey": self._sesskey}, json=payload)
            body = r.json()
        except (httpx.HTTPError, ValueError) as e:
            raise ISpaceError(f"{method}: AJAX request failed ({type(e).__name__})") from None
        if not isinstance(body, list) or not body:
            raise ISpaceError(f"{method}: empty AJAX response")
        row = body[0]
        if row.get("error"):
            exc = row.get("exception") or {}
            msg = exc.get("message") or exc.get("errorcode") or "AJAX error"
            err = ISpaceError(f"{method}: {redact(str(msg), self._sesskey or '')}")
            err.errorcode = exc.get("errorcode") or ""
            raise err
        return redact(row.get("data"), self._sesskey or "")

    def call(self, fn: str, **params):
        """WS REST when a token is selected; otherwise the same method name via AJAX sesskey."""
        if self._ws_mode():
            return self._call_ws(fn, **params)
        return self.ajax(fn, params)

    def _call_ws(self, fn: str, **params):
        for retry in (True, False):
            tok = self.token()
            try:
                d = self.http.post(f"{self.site_url}/webservice/rest/server.php", data={
                    **_flatten(params), "wstoken": tok, "wsfunction": fn, "moodlewsrestformat": "json"}).json()
            except (httpx.HTTPError, ValueError) as e:
                raise ISpaceError(f"{fn}: request failed ({type(e).__name__})") from None
            if isinstance(d, dict) and d.get("exception"):
                # A renewed login may belong to another user. Callers that snapshot
                # session_generation (notice collection) discard the mixed result.
                if retry and d.get("errorcode") == "invalidtoken" and not os.environ.get("ISPACE_TOKEN"):
                    self._token = self._uid = None
                    self.moodle_version = None
                    self.session_generation += 1
                    continue
                raise ISpaceError(f"{fn}: {redact(str(d.get('message')), tok)}")
            return redact(d, tok)

    def get_html(self, path: str, **params) -> str:
        self.ensure_web()
        url = path if path.startswith("http") else f"{self.site_url}/{path.lstrip('/')}"
        try:
            r = self.http.get(url, params=params or None)
        except httpx.HTTPError as e:
            raise ISpaceError(f"GET failed ({type(e).__name__})") from None
        if r.status_code >= 400:
            raise ISpaceError(f"GET {urlparse(url).path} refused (HTTP {r.status_code}).")
        return r.text

    def _remember_site(self, info: dict) -> None:
        try:
            self._uid = int(info["userid"])
        except (TypeError, ValueError, KeyError):
            raise ISpaceError("iSpace site info did not identify the signed-in user.") from None
        build = str(info.get("version", "")).split(".", 1)[0]
        if build.isascii() and build.isdigit():
            self.moodle_version = int(build)
        if info.get("fullname"):
            self._fullname = info.get("fullname")

    # ---- high-level ----
    def userid(self) -> int:
        if self._uid is not None:
            return self._uid
        try:
            self._remember_site(self.call("core_webservice_get_site_info"))
            return self._uid
        except ISpaceError as e:
            if self._ws_mode() or not _method_missing(e):
                raise
        self.ensure_web()
        if self._uid is not None:
            return self._uid
        dash = self.get_html("/my/")
        m = re.search(r'/user/profile\.php\?id=(\d+)', dash) or re.search(r'data-user-id="(\d+)"', dash)
        if not m:
            raise ISpaceError("Could not determine Moodle user id.")
        self._uid = int(m.group(1))
        return self._uid

    def site_info(self) -> dict:
        try:
            d = self.call("core_webservice_get_site_info")
            if isinstance(d, dict) and "userid" in d:
                self._remember_site(d)
                return {k: d.get(k) for k in ("sitename", "fullname", "userid", "release")} | {
                    "functions": sorted(f["name"] for f in d.get("functions", [])),
                    "auth": "token" if self._ws_mode() else "web"}
        except ISpaceError as e:
            if self._ws_mode() or not _method_missing(e):
                raise
        pub = {}
        try:
            pub = self.ajax("tool_mobile_get_public_config", {}) or {}
        except ISpaceError:
            pass
        uid = self.userid()
        fullname = self._fullname
        try:
            users = self.ajax("core_user_get_users_by_field", {"field": "id", "values": [uid]}) or []
            if users:
                fullname = users[0].get("fullname") or fullname
                self._fullname = fullname
        except ISpaceError:
            pass
        return {"sitename": pub.get("sitename") or "iSpace", "fullname": fullname, "userid": uid,
                "release": pub.get("version") or pub.get("release"), "functions": [], "auth": "web"}

    def courses(self) -> list[dict]:
        try:
            rows = self.call("core_enrol_get_users_courses", userid=self.userid())
            if isinstance(rows, list):
                return _course_rows(rows)
        except ISpaceError as e:
            if self._ws_mode() or not _method_missing(e):
                raise
        data = self.ajax("core_course_get_enrolled_courses_by_timeline_classification",
                         {"classification": "all", "limit": 0, "offset": 0, "sort": "fullname"})
        courses = (data or {}).get("courses") if isinstance(data, dict) else data
        return _course_rows(courses or [])

    def _course_state(self, courseid: int) -> dict:
        raw = self.ajax("core_courseformat_get_state", {"courseid": int(courseid)})
        return json.loads(raw) if isinstance(raw, str) else (raw or {})

    def course_contents(self, courseid: int) -> list[dict]:
        try:
            sections = self.call("core_course_get_contents", courseid=int(courseid))
            if isinstance(sections, list):
                return [{"section": s.get("name"), "modules": [
                    {"name": m.get("name"), "type": m.get("modname"), "files": [
                        {"filename": f.get("filename"), "filesize": f.get("filesize"), "fileurl": f.get("fileurl")}
                        for f in m.get("contents", []) if f.get("type") == "file"]}
                    for m in s.get("modules", [])]} for s in sections]
        except ISpaceError as e:
            if self._ws_mode() or not _method_missing(e):
                raise
        state = self._course_state(courseid)
        sections = {str(s["id"]): s for s in state.get("section") or []}
        cms = {str(c["id"]): c for c in state.get("cm") or []}
        order = (state.get("course") or {}).get("sectionlist") or list(sections)
        out = []
        for sid in order:
            s = sections.get(str(sid))
            if not s:
                continue
            mods = []
            for cmid in s.get("cmlist") or []:
                cm = cms.get(str(cmid))
                if not cm or not cm.get("uservisible", True):
                    continue
                mod = {"name": cm.get("name"), "type": cm.get("module"), "files": [], "url": cm.get("url"),
                       "cmid": int(cm["id"])}
                if cm.get("module") == "resource" and cm.get("url"):
                    fname = cm.get("name") or "file"
                    mod["files"] = [{"filename": fname, "filesize": None, "fileurl": cm["url"]}]
                elif cm.get("module") == "folder" and cm.get("url"):
                    mod["files"] = self._folder_files(cm["url"])
                mods.append(mod)
            out.append({"section": s.get("title") or s.get("rawtitle") or f"Section {s.get('number')}",
                        "modules": mods})
        return out

    def _folder_files(self, folder_url: str) -> list[dict]:
        try:
            page = self.get_html(folder_url)
        except ISpaceError:
            return []
        files = []
        for url, name in re.findall(r'href="([^"]*pluginfile\.php[^"]+)"[^>]*>([^<]*)', page):
            fname = _strip_tags(name) or unquote(urlparse(url).path.rsplit("/", 1)[-1])
            files.append({"filename": fname, "filesize": None, "fileurl": html.unescape(url)})
        if not files:
            for url in re.findall(r'href="([^"]*pluginfile\.php[^"]+)"', page):
                fname = unquote(urlparse(html.unescape(url)).path.rsplit("/", 1)[-1])
                files.append({"filename": fname, "filesize": None, "fileurl": html.unescape(url)})
        return files

    def assignments(self, courseids=None) -> list[dict]:
        try:
            ids = courseids or [c["id"] for c in self.courses()]
            payload = self.call("mod_assign_get_assignments", courseids=[int(x) for x in ids])
            if isinstance(payload, dict) and "courses" in payload:
                return _assignment_rows(payload)
        except ISpaceError as e:
            if self._ws_mode() or not _method_missing(e):
                raise
        courses = self.courses()
        wanted = {int(x) for x in courseids} if courseids else {c["id"] for c in courses}
        names = {c["id"]: c["fullname"] for c in courses}
        due_by_cmid = self._assign_dues_from_calendar()
        rows = []
        for cid in wanted:
            try:
                state = self._course_state(cid)
            except ISpaceError:
                continue
            for cm in state.get("cm") or []:
                if cm.get("module") != "assign" or not cm.get("uservisible", True):
                    continue
                cmid = int(cm["id"])
                due_ts = due_by_cmid.get(cmid, 0)
                rows.append({"assignid": cmid, "cmid": cmid, "course": names.get(cid, str(cid)),
                             "courseid": cid, "name": cm.get("name"),
                             "due": fmt_time(due_ts) if due_ts else None, "due_ts": due_ts or 0,
                             "intro": "", "attachments": [], "url": cm.get("url")})
        return rows

    def _assign_dues_from_calendar(self) -> dict[int, int]:
        """Map assign course-module id → due timestamp via calendar action events."""
        now = int(time.time())
        try:
            data = self.ajax("core_calendar_get_action_events_by_timesort", {
                "timesortfrom": now - 120 * 86400, "timesortto": now + 365 * 86400, "limitnum": 50})
        except ISpaceError:
            return {}
        out: dict[int, int] = {}
        for e in (data or {}).get("events") or []:
            if e.get("modulename") != "assign" and e.get("component") != "mod_assign":
                continue
            cmid = None
            url = (e.get("action") or {}).get("url") or e.get("url") or ""
            m = re.search(r"/mod/assign/view\.php\?id=(\d+)", url)
            if m:
                cmid = int(m.group(1))
            elif e.get("instance"):
                cmid = int(e["instance"])
            if cmid and e.get("eventtype") in ("due", "gradingdue", None, ""):
                ts = int(e.get("timesort") or e.get("timestart") or 0)
                if ts and (cmid not in out or e.get("eventtype") == "due"):
                    out[cmid] = ts
        return out

    def submission_status(self, assignid: int) -> dict:
        try:
            payload = self.call("mod_assign_get_submission_status", assignid=int(assignid))
            if isinstance(payload, dict) and "lastattempt" in payload:
                return _submission_row(assignid, payload)
        except ISpaceError as e:
            if self._ws_mode() or not _method_missing(e):
                raise
        page = self.get_html("/mod/assign/view.php", id=int(assignid))
        rows = {_strip_tags(a): _strip_tags(b)
                for a, b in re.findall(r'<th[^>]*scope="row"[^>]*>(.*?)</th>\s*<td[^>]*>(.*?)</td>', page, re.S)}
        status_raw = rows.get("Submission status", "")
        status = ("submitted" if "submitted for grading" in status_raw.lower()
                  else "draft" if "draft" in status_raw.lower()
                  else "new" if "no submission" in status_raw.lower() or not status_raw
                  else status_raw)
        graded = rows.get("Grading status", "")
        files = []
        for url, name in re.findall(
                r'href="([^"]*pluginfile\.php[^"]*assignsubmission_file[^"]*)"[^>]*>([^<]+)', page):
            files.append({"filename": _strip_tags(name), "filesize": None, "fileurl": html.unescape(url)})
        if not files and "File submissions" in rows and rows["File submissions"]:
            fn = rows["File submissions"].split("  ")[0].strip()
            if fn and "no file" not in fn.lower():
                files.append({"filename": fn, "filesize": None})
        can_edit = "editsubmission" in page and "locked" not in (rows.get("Submission status", "") + graded).lower()
        locked = "submission is locked" in page.lower()
        return {"assignid": int(assignid), "status": status, "modified": rows.get("Last modified") or None,
                "graded_status": graded or None, "can_edit": can_edit, "locked": locked,
                "files": files, "grade": rows.get("Grade")}

    def upcoming_deadlines(self, days: float = 14, include_overdue: bool = False) -> list[dict]:
        now = time.time()
        rows = []
        for a in self.assignments():
            due = a["due_ts"]
            if due and (now <= due <= now + days * 86400 or (include_overdue and now - 30 * 86400 <= due < now)):
                left = int(due - now)
                rows.append({"due": a["due"], "due_ts": due, "course": a["course"], "name": a["name"],
                             "assignid": a["assignid"],
                             "in": f"{left // 86400}d {left % 86400 // 3600}h" if left >= 0 else "OVERDUE"})
        return sorted(rows, key=lambda r: r["due_ts"])

    def download_file(self, fileurl: str, dest_dir: str = "") -> dict:
        u, b = urlparse(fileurl), urlparse(self.site_url)
        if u.scheme not in ("http", "https") or u.netloc.lower() != b.netloc.lower():
            raise ISpaceError(f"Refusing to download: URL host must be {b.netloc}")
        q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if k.lower() != "token"]
        if self._ws_mode():
            url = urlunparse(u._replace(query=urlencode(q + [("token", self.token())])))
            return self._download_bytes(url, dest_dir, stream_token=True)
        self.ensure_web()
        url = urlunparse(u._replace(query=urlencode(q)))
        return self._download_bytes(url, dest_dir, stream_token=False)

    def _download_bytes(self, url: str, dest_dir: str, stream_token: bool) -> dict:
        dest = Path(dest_dir).expanduser() if dest_dir else Path.home() / "Downloads" / "ispace"
        dest.mkdir(parents=True, exist_ok=True)
        try:
            if stream_token:
                with self.http.stream("GET", url) as r:
                    if r.status_code != 200 or "json" in r.headers.get("content-type", ""):
                        raise ISpaceError(f"Download refused by the server (HTTP {r.status_code}).")
                    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", unquote(Path(urlparse(url).path).name)).strip(" .") or "download"
                    target = self._unused_target(dest, name)
                    with open(target, "wb") as f:
                        for chunk in r.iter_bytes():
                            f.write(chunk)
            else:
                r = self.http.get(url)
                ctype = r.headers.get("content-type", "")
                if "html" in ctype and "pluginfile.php" not in str(r.url):
                    m = re.search(r'href="([^"]*pluginfile\.php[^"]+)"', r.text)
                    if m:
                        return self.download_file(html.unescape(m.group(1)), dest_dir)
                    raise ISpaceError("Download refused by the server (got HTML instead of a file).")
                if r.status_code != 200 or "json" in ctype:
                    raise ISpaceError(f"Download refused by the server (HTTP {r.status_code}).")
                name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_",
                              unquote(Path(urlparse(str(r.url)).path).name)).strip(" .") or "download"
                target = self._unused_target(dest, name)
                target.write_bytes(r.content)
        except httpx.HTTPError as e:
            raise ISpaceError(f"Download failed ({type(e).__name__}).") from None
        return {"path": str(target), "bytes": target.stat().st_size}

    @staticmethod
    def _unused_target(dest: Path, name: str) -> Path:
        target, i = dest / name, 1
        while target.exists():
            target = dest / f"{Path(name).stem} ({i}){Path(name).suffix}"
            i += 1
        return target

    def upload_and_save_submission(self, assignid: int, file_paths: list[str]) -> dict:
        paths = [Path(p).expanduser() for p in file_paths]
        if not paths:
            raise ISpaceError("No files given.")
        if self._ws_mode():
            return self._upload_ws(int(assignid), paths)
        return self._upload_web(int(assignid), paths)

    def _upload_ws(self, assignid: int, paths: list[Path]) -> dict:
        itemid = 0
        try:
            for p in paths:
                with open(p, "rb") as fh:
                    d = self.http.post(f"{self.site_url}/webservice/upload.php", files={"file_1": (p.name, fh)},
                                       data={"token": self.token(), "filearea": "draft", "itemid": str(itemid)}).json()
                itemid = d[0]["itemid"]
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, OSError):
            raise ISpaceError("Upload failed.") from None
        warn = self._call_ws("mod_assign_save_submission", assignmentid=int(assignid),
                             plugindata={"files_filemanager": itemid})
        if warn:
            raise ISpaceError(f"save_submission returned warnings: {json.dumps(warn)[:300]}")
        return {"saved": True, "assignid": int(assignid), "files": [p.name for p in paths],
                "note": "Saved as a draft; not yet submitted for grading."}

    def _upload_web(self, cmid: int, paths: list[Path]) -> dict:
        """Web mode assignid is the course-module id (mod/assign/view.php?id=)."""
        self.ensure_web()
        try:
            edit = self.http.get(f"{self.site_url}/mod/assign/view.php",
                                 params={"id": cmid, "action": "editsubmission"})
        except httpx.HTTPError as e:
            raise ISpaceError(f"Could not open submission form ({type(e).__name__}).") from None
        html_page = edit.text
        if "files_filemanager" not in html_page:
            raise ISpaceError("Submission form has no file picker (assignment may be locked or closed).")
        sesskey = self._extract_sesskey(html_page) or self._sesskey
        item_m = re.search(r'value="(\d+)"[^>]*name="files_filemanager"|name="files_filemanager"[^>]*value="(\d+)"',
                           html_page)
        if not item_m:
            raise ISpaceError("Could not find draft itemid on the submission form.")
        itemid = next(g for g in item_m.groups() if g)
        client_m = re.search(r'"client_id"\s*:\s*"(\w+)"', html_page)
        client_id = client_m.group(1) if client_m else ""
        ctx_m = re.search(r'"context"\s*:\s*\{"id":(\d+)', html_page)
        ctx_id = ctx_m.group(1) if ctx_m else ""
        repos_m = re.search(r'"repositories"\s*:\s*(\{(?:[^{}]|\{[^{}]*\})*\})', html_page)
        try:
            repos = json.loads(repos_m.group(1)) if repos_m else {}
            repo_id = next(str(v["id"]) for v in repos.values() if v.get("type") == "upload")
        except StopIteration:
            raise ISpaceError("Upload repository is not available on this assignment.") from None
        except (ValueError, TypeError) as e:
            raise ISpaceError(f"Could not parse file picker ({type(e).__name__}).") from None
        author_m = re.search(r'"author"\s*:\s*"([^"]*)"', html_page)
        author = html.unescape(author_m.group(1)) if author_m else ""
        try:
            for p in paths:
                with open(p, "rb") as fh:
                    r = self.http.post(f"{self.site_url}/repository/repository_ajax.php",
                                       params={"action": "upload"},
                                       data={"repo_id": repo_id, "title": p.name, "ctx_id": ctx_id, "itemid": itemid,
                                             "env": "filemanager", "sesskey": sesskey, "client_id": client_id,
                                             "savepath": "/", "author": author},
                                       files={"repo_upload_file": (p.name, fh)})
                    body = r.json()
                if isinstance(body, dict) and body.get("error"):
                    raise ISpaceError(f"Upload failed: {redact(str(body.get('error')))}")
        except ISpaceError:
            raise
        except (httpx.HTTPError, ValueError, OSError):
            raise ISpaceError("Upload failed.") from None
        hidden = dict(re.findall(r'<input[^>]*type="hidden"[^>]*name="([^"]+)"[^>]*value="([^"]*)"', html_page, re.I))
        for name, val in re.findall(r'<input[^>]*name="([^"]+)"[^>]*type="hidden"[^>]*value="([^"]*)"', html_page, re.I):
            hidden.setdefault(name, val)
        hidden.update({"id": str(cmid), "action": "savesubmission", "sesskey": sesskey,
                       "files_filemanager": itemid, "_qf__mod_assign_submission_form": "1"})
        try:
            save = self.http.post(f"{self.site_url}/mod/assign/view.php", data=hidden)
        except httpx.HTTPError as e:
            raise ISpaceError(f"save_submission failed ({type(e).__name__}).") from None
        if save.status_code >= 400:
            raise ISpaceError("save_submission was refused by the server.")
        return {"saved": True, "assignid": int(cmid), "files": [p.name for p in paths],
                "note": "Saved as a draft; not yet submitted for grading."}

    def submit_for_grading(self, assignid: int) -> dict:
        if self._ws_mode():
            warn = self._call_ws("mod_assign_submit_for_grading", assignmentid=int(assignid),
                                 acceptsubmissionstatement=1)
            if warn:
                raise ISpaceError(f"submit_for_grading returned warnings: {json.dumps(warn)[:300]}")
            return {"submitted": True, "assignid": int(assignid)}
        self.ensure_web()
        cmid = int(assignid)
        try:
            page = self.http.get(f"{self.site_url}/mod/assign/view.php", params={"id": cmid, "action": "submit"})
        except httpx.HTTPError as e:
            raise ISpaceError(f"submit_for_grading failed ({type(e).__name__}).") from None
        sesskey = self._extract_sesskey(page.text) or self._sesskey
        action = "confirmsubmit" if "confirmsubmit" in page.text else "submit"
        data = {"id": str(cmid), "action": action, "sesskey": sesskey, "submitbutton": "Continue"}
        if re.search(r'name="submissionstatement"', page.text):
            data["submissionstatement"] = "1"
        try:
            r = self.http.post(f"{self.site_url}/mod/assign/view.php", data=data)
        except httpx.HTTPError as e:
            raise ISpaceError(f"submit_for_grading failed ({type(e).__name__}).") from None
        status = self.submission_status(cmid)
        if status.get("status") != "submitted" and "submitted for grading" not in (r.text or "").lower():
            raise ISpaceError("submit_for_grading did not result in a submitted status.")
        return {"submitted": True, "assignid": cmid}

    # ---- pages used when the AJAX service does not expose the mobile webservice ----
    def forum_posts(self, cmid: int, course_name: str | None = None, max_chars: int = 2000) -> list[dict]:
        """Best-effort announcement/forum scrape. Empty when the forum has no server-rendered posts."""
        page = self.get_html("/mod/forum/view.php", id=int(cmid))
        forum_name = None
        m = re.search(r'data-name="([^"]+)"', page)
        if m:
            forum_name = html.unescape(m.group(1))
        posts = []
        for url, disc, title in re.findall(r'href="([^"]*discuss\.php\?d=(\d+)[^"]*)"[^>]*>([^<]+)', page):
            try:
                dpage = self.get_html(html.unescape(url))
            except ISpaceError:
                continue
            subj_m = re.search(r'class="[^"]*discussionname[^"]*"[^>]*>(.*?)</', dpage, re.S)
            subject = _strip_tags(subj_m.group(1) if subj_m else title)
            body_m = re.search(r'class="[^"]*post-content-container[^"]*"[^>]*>(.*?)</div>', dpage, re.S)
            text = html_to_text(body_m.group(1) if body_m else "")
            ts_m = (re.search(r'data-region="times"[^>]*>.*?<time[^>]*datetime="([^"]+)"', dpage, re.S)
                    or re.search(r'<time[^>]*datetime="([^"]+)"', dpage, re.S))
            ts = 0
            if ts_m:
                try:
                    ts = int(datetime.fromisoformat(ts_m.group(1).replace("Z", "+00:00")).timestamp())
                except ValueError:
                    ts = 0
            posts.append({"id": int(disc), "discussion": int(disc), "course": course_name, "forum": forum_name,
                          "title": subject, "author": None, "date": fmt_time(ts) if ts else None, "ts": ts,
                          "text": text[:max_chars or None]})
        return posts

    def page_text(self, cmid: int, course_name: str | None = None, name: str = "", max_chars: int = 2000) -> dict | None:
        page = self.get_html("/mod/page/view.php", id=int(cmid))
        body = re.search(r'class="[^"]*box[^"]*generalbox[^"]*"[^>]*>(.*?)</div>', page, re.S)
        if not body:
            body = re.search(r'role="main"[^>]*>(.*?)</section>', page, re.S)
        text = html_to_text(body.group(1) if body else "")
        if not text:
            return None
        return {"id": int(cmid), "course": course_name, "kind": "page", "name": name or f"page-{cmid}",
                "date": None, "ts": 0, "text": text[:max_chars or None]}

    def label_texts(self, courseid: int, course_name: str | None = None, max_chars: int = 2000) -> list[dict]:
        try:
            state = self._course_state(courseid)
        except ISpaceError:
            return []
        labels = [cm for cm in state.get("cm") or [] if cm.get("module") == "label" and cm.get("uservisible", True)]
        if not labels:
            return []
        page = self.get_html("/course/view.php", id=int(courseid))
        out = []
        for cm in labels:
            cmid = cm["id"]
            block = re.search(rf'<li[^>]*id="module-{cmid}"[^>]*>.*?</li>', page, re.S)
            text = html_to_text(block.group(0) if block else "")
            ts = int(cm.get("timemodified") or 0)
            if text:
                out.append({"id": int(cmid), "course": course_name, "kind": "label",
                            "name": cm.get("name") or f"label-{cmid}", "date": fmt_time(ts) if ts else None,
                            "ts": ts, "text": text[:max_chars or None]})
        return out

"""iSpace (Moodle) client: web-session auth (form login) as primary; optional wstoken if set.

Never exposes the token or password. School-mail code uses config_dir() from this module and does not
share this session. Account-scoped reminders still read site_url, userid(), moodle_version and
session_generation (which changes when a login is invalidated).
"""
import html
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from http.cookiejar import CookieJar, DefaultCookiePolicy
from itertools import count
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urljoin, urlparse, urlunparse

import httpx

from . import html_parse
from ._files import open_exclusive_binary, sanitize_filename

TZ = timezone(timedelta(hours=8))  # BNBU is UTC+8 all year
MOODLE_4_0 = 2022041900
_GET_REDIRECTS = {301, 302, 303}
_REDIRECTS = _GET_REDIRECTS | {307, 308}
_EXPIRED_CODES = {"invalidsesskey", "servicerequireslogin", "requireloginerror", "requirelogin", "invalidlogin"}
_READ_METHODS = {
    "core_calendar_get_action_events_by_timesort", "core_course_get_contents",
    "core_course_get_enrolled_courses_by_timeline_classification", "core_courseformat_get_state",
    "core_enrol_get_users_courses", "core_message_get_messages", "core_user_get_users_by_field",
    "core_webservice_get_site_info", "mod_assign_get_assignments", "mod_assign_get_submission_status",
    "mod_forum_get_discussion_posts", "mod_forum_get_forum_discussions", "mod_forum_get_forums_by_courses",
    "mod_label_get_labels_by_courses", "mod_page_get_pages_by_courses", "tool_mobile_get_public_config",
}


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
        s = re.sub(r"(?i)(\bsesskey=)[^&;\s\"'<>]+", r"\1REDACTED", s)
        s = re.sub(r'(?i)("sesskey"\s*:\s*")(?:\\.|[^"\\])*"', r'\1REDACTED"', s)
        return s.replace(token, "REDACTED") if token else s
    if isinstance(obj, list):
        return [redact(x, token) for x in obj]
    if isinstance(obj, dict):
        return {k: "REDACTED" if isinstance(k, str) and k.lower() == "sesskey" else redact(v, token)
                for k, v in obj.items()}
    return obj


def fmt_time(ts) -> str | None:
    return datetime.fromtimestamp(int(ts), TZ).strftime("%Y-%m-%d %H:%M (%a) UTC+8") if ts else None


def normalize_iso8601(value: str) -> str:
    """Normalize timezone and fractional seconds for datetime.fromisoformat on Python 3.10."""
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    value = re.sub(r"([ T]\d{2}:\d{2}:\d{2})[.,]([0-9]+)",
                   lambda m: m[1] + "." + m[2][:6].ljust(6, "0"), value)
    return re.sub(r"([+-][0-9]{2})([0-9]{2})$", r"\1:\2", value)


def html_to_text(s) -> str:
    """HTML to readable plain text."""
    s = re.sub(r"(?is)<(script|style).*?</\1>", "", s or "")
    s = re.sub(r"(?i)<li\b[^>]*>", "\n- ", s)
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


def _origin(url: str) -> tuple[str, str, int] | None:
    try:
        parsed = httpx.URL(url)
        if parsed.scheme in ("http", "https") and parsed.host and not parsed.userinfo:
            port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
            return parsed.scheme, parsed.host, port
    except (httpx.InvalidURL, ValueError):
        pass
    return None


def _same_origin(url: str, site_url: str) -> bool:
    origin = _origin(url)
    return origin is not None and origin == _origin(site_url)


def _input_value(source: str, name: str) -> str | None:
    return next((attrs.get("value") for attrs in html_parse.parse_inputs(source) if attrs.get("name") == name), None)


def _login_page(source: str) -> bool:
    return "logintoken" in source.lower() and any(
        attrs.get("name") == "logintoken" for attrs in html_parse.parse_inputs(source))


def _has_class(attrs: dict, *classes: str) -> bool:
    return any(name in attrs.get("class", "").split() for name in classes)


def _hidden_fields(form: dict) -> dict:
    return {control.attrs["name"]: control.attrs.get("value", "") for control in form["controls"]
            if control.tag == "input" and control.attrs.get("type", "").lower() == "hidden"
            and control.attrs.get("name") and "disabled" not in control.attrs}


def _include_submission_statement(form: dict, data: dict) -> None:
    for control in form["controls"]:
        attrs = control.attrs
        if (attrs.get("name") == "submissionstatement" and "disabled" not in attrs
                and attrs.get("type", "").lower() != "hidden"):
            data["submissionstatement"] = attrs.get("value") or "1"


def _url_matches(link: str, filename: str) -> bool:
    try:
        return filename in urlparse(link).path.split("/")
    except ValueError:
        return False


def _course_rows(rows) -> list[dict]:
    return [{"id": int(c["id"]), "shortname": c.get("shortname"), "fullname": c.get("fullname"),
             "progress": c.get("progress")} for c in rows]


def _assignment_rows(payload: dict, web: bool = False) -> list[dict]:
    return [{"assignid": (a.get("cmid") or a["id"]) if web else a["id"],
             "course": c.get("fullname"), "name": a.get("name"),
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
        # HTTPX extracts Set-Cookie even with redirects disabled. Keep its
        # automatic jar empty; the web session owns the cookies explicitly.
        self.http = httpx.Client(timeout=60, follow_redirects=False,
                                 cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=())),
                                 limits=httpx.Limits(max_connections=8, max_keepalive_connections=8))
        self.site_url = base_url()
        self.session_generation = 0
        self.moodle_version = None
        self._token: str | None = None
        self._uid: int | None = None
        self._sesskey: str | None = None
        self._web_ok = False
        self._web_cookies = httpx.Cookies()
        self._fullname: str | None = None
        self._auth_lock = threading.RLock()
        self._cache_lock = threading.Lock()
        self._cache = {}
        self._cache_revision = 0
        self._missing_ajax: set[str] = set()
        self._read2_supported: bool | None = None

    def _ws_mode(self) -> bool:
        with self._auth_lock:
            return bool(os.environ.get("ISPACE_TOKEN") or self._token)

    # ---- auth ----
    def ensure_web(self) -> None:
        with self._auth_lock:
            if not (self._web_ok and self._sesskey):
                self._web_login()

    def _invalidate_web(self, generation: int | None = None) -> None:
        with self._auth_lock:
            if generation is not None and generation != self.session_generation:
                return
            self.session_generation += 1
            self._web_ok = False
            self._sesskey = self._uid = self._fullname = self.moodle_version = None
            self._read2_supported = None
            self._web_cookies = httpx.Cookies()
            self._clear_cache()

    def _local_url(self, base: str, location: str) -> str:
        try:
            url = urljoin(base, location)
        except ValueError:
            url = ""
        if not _same_origin(url, self.site_url):
            raise ISpaceError("iSpace URL points to an untrusted origin.")
        return url

    def _login_page_get(self, url: str, session, response=None) -> httpx.Response:
        retry_transport = True
        for _ in range(7):
            if response is None:
                try:
                    response = self._request("GET", url, session=session)
                except httpx.TransportError:
                    if not retry_transport:
                        raise
                    retry_transport = False
                    response = self._request("GET", url, session=session)
            if response.status_code not in _GET_REDIRECTS or not response.headers.get("Location"):
                return response.raise_for_status()
            url = self._local_url(str(response.url), response.headers["Location"])
            response = None
        raise ISpaceError("iSpace login redirected too many times.")

    def _web_login(self) -> None:
        """Moodle login/index.php form (not BNBU SSO SPA). Sets MoodleSession + sesskey."""
        user, pw = get_credentials()
        login = f"{self.site_url}/login/index.php"
        cookies = httpx.Cookies()
        session = self.session_generation, cookies
        try:
            page = self._login_page_get(login, session)
            logintoken = _input_value(page.text, "logintoken")
            if not logintoken:
                raise ISpaceError("iSpace login page has no logintoken (unexpected HTML).")
            r = self._request("POST", login, session=session, data={
                "username": user, "password": pw, "logintoken": logintoken, "anchor": ""})
            page_text = self._login_page_get(login, session, r).text
            if _login_page(page_text):
                raise ISpaceError("iSpace login failed: invalid credentials.")
            sesskey = self._extract_sesskey(page_text)
            if not sesskey:
                page_text = self._login_page_get(f"{self.site_url}/my/", session).text
                sesskey = self._extract_sesskey(page_text)
        except httpx.HTTPError as e:
            raise ISpaceError(f"Could not log in to iSpace ({type(e).__name__}).") from None
        if "MoodleSession" not in cookies:
            raise ISpaceError("iSpace login failed: no session cookie (check username/password).")
        if not sesskey:
            raise ISpaceError("iSpace login ok but no sesskey found on the dashboard.")
        self._sesskey = sesskey
        self._web_cookies = cookies
        if self.moodle_version is None and html_parse.extract_elements(page_text, predicate=lambda attrs: (
                attrs.get("id") in ("courseindex", "theme_boost-drawers-courseindex", "theme_boost-drawers-blocks")
                or (attrs.get("data-region") == "mainpage" and _has_class(attrs, "drawers")))):
            self.moodle_version = MOODLE_4_0
        name = re.search(r'"fullname"\s*:\s*"([^"]+)"', page_text)
        if name and not self._fullname:
            self._fullname = html.unescape(name.group(1))
        self._web_ok = True

    @staticmethod
    def _extract_sesskey(text: str) -> str | None:
        m = re.search(r"""(?:["']sesskey["']|\bsesskey)\s*:\s*["']([^"']+)["']""", text)
        return m.group(1) if m else _input_value(text, "sesskey")

    def _login(self) -> str:
        """Optional mobile/WS token via login/token.php. Used only on the webservice path."""
        user, pw = get_credentials()
        try:
            d = self._request("POST", f"{self.site_url}/login/token.php",
                              data={"username": user, "password": pw, "service": "moodle_mobile_app"}
                              ).raise_for_status().json()
        except (httpx.HTTPError, ValueError) as e:
            raise ISpaceError(f"Could not log in to iSpace ({type(e).__name__}).") from None
        if not isinstance(d, dict):
            raise ISpaceError("iSpace login returned an invalid response.")
        if not isinstance(d.get("token"), str) or not d["token"]:
            raise ISpaceError("iSpace login failed: " + redact(str(d.get("error", "unknown error")), pw))
        return d["token"]

    def token(self) -> str:
        with self._auth_lock:
            if not self._token:
                self._token = os.environ.get("ISPACE_TOKEN") or self._login()
            return self._token

    # ---- transport ----
    def _request(self, method: str, url: str, *, session=None, stream=False, **kwargs) -> httpx.Response:
        request = self.http.build_request(method, url, **kwargs)
        request.headers.pop("cookie", None)
        if session is not None:
            with self._auth_lock:
                session[1].set_cookie_header(request)
        response = self.http.send(request, follow_redirects=False, stream=stream)
        if not stream:
            self._merge_web_cookies(session, response)
        return response

    def _merge_web_cookies(self, session, response: httpx.Response) -> None:
        if session is not None and "Set-Cookie" in response.headers:
            generation, cookies = session
            with self._auth_lock:
                if generation == self.session_generation:
                    cookies.extract_cookies(response)

    def _web_request(self, operation, read: bool):
        renew = retry_transport = read
        while True:
            with self._auth_lock:
                self.ensure_web()
                generation = self.session_generation
                sesskey, session = self._sesskey, (generation, self._web_cookies)
            try:
                return operation(sesskey, session)
            except httpx.TransportError:
                if not retry_transport:
                    raise
                retry_transport = False
            except ISpaceError as e:
                if getattr(e, "errorcode", "") not in _EXPIRED_CODES:
                    raise
                self._invalidate_web(generation)
                if not renew:
                    raise
                renew = False

    @staticmethod
    def _web_expired() -> ISpaceError:
        error = ISpaceError("iSpace web session expired.")
        error.errorcode = "requirelogin"
        return error

    def _check_web_response(self, response: httpx.Response) -> None:
        if response.status_code in _GET_REDIRECTS | {401, 403} or _login_page(response.text):
            raise self._web_expired()

    def _clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()
            self._cache_revision += 1

    def _cached(self, key, fetch):
        with self._cache_lock:
            expires, value = self._cache.get(key, (0, None))
            if expires > time.monotonic():
                return deepcopy(value)
            revision = self._cache_revision
        value = fetch()
        with self._cache_lock:
            if revision == self._cache_revision:
                self._cache[key] = (time.monotonic() + 30, deepcopy(value))
        return value

    def _write_post(self, url: str, **kwargs) -> httpx.Response:
        try:
            return self._request("POST", url, **kwargs)
        finally:
            self._clear_cache()

    def ajax(self, method: str, args: dict | None = None):
        """Call Moodle lib/ajax/service.php with the web sesskey."""
        with self._cache_lock:
            if method in self._missing_ajax:
                err = ISpaceError(f"{method}: Web service is not available")
                err.errorcode = "servicenotavailable"
                raise err
        read = method in _READ_METHODS
        payload = [{"index": 0, "methodname": method, "args": args or {}}]

        def request(sesskey, session):
            url = f"{self.site_url}/lib/ajax/service.php"
            kw = {"params": {"sesskey": sesskey}, "json": payload, "session": session}
            r = self._request("POST", url, **kw) if read else self._write_post(url, **kw)
            self._check_web_response(r)
            body = r.json()
            row = body[0] if isinstance(body, list) and body else body
            if not isinstance(row, dict) or not {"error", "errorcode", "exception"}.intersection(row):
                raise ISpaceError(f"{method}: invalid AJAX response")
            if row.get("error") or row.get("errorcode") or row.get("exception"):
                exc = row.get("exception")
                if not isinstance(exc, dict):
                    exc = row
                msg = exc.get("message") or exc.get("errorcode") or "AJAX error"
                err = ISpaceError(f"{method}: {redact(str(msg), sesskey or '')}")
                err.errorcode = str(exc.get("errorcode") or "").lower()
                if _method_missing(err):
                    with self._cache_lock:
                        self._missing_ajax.add(method)
                raise err
            r.raise_for_status()
            return redact(row.get("data"), sesskey or "")

        try:
            return self._web_request(request, read)
        except (httpx.HTTPError, ValueError) as e:
            raise ISpaceError(f"{method}: AJAX request failed ({type(e).__name__})") from None

    def call(self, fn: str, **params):
        """WS REST when a token is selected; otherwise the same method name via AJAX sesskey."""
        if self._ws_mode():
            return self._call_ws(fn, **params)
        return self.ajax(fn, params)

    def _call_ws(self, fn: str, **params):
        read = fn in _READ_METHODS
        for retry in (True, False):
            with self._auth_lock:
                tok, generation = self.token(), self.session_generation
            try:
                url = f"{self.site_url}/webservice/rest/server.php"
                data = {**_flatten(params), "wstoken": tok, "wsfunction": fn, "moodlewsrestformat": "json"}
                r = self._request("POST", url, data=data) if read else self._write_post(url, data=data)
                d = r.raise_for_status().json()
            except (httpx.HTTPError, ValueError) as e:
                raise ISpaceError(f"{fn}: request failed ({type(e).__name__})") from None
            if isinstance(d, dict) and d.get("exception"):
                # A renewed login may belong to another user. Callers that snapshot
                # session_generation (notice collection) discard the mixed result.
                if d.get("errorcode") == "invalidtoken" and not os.environ.get("ISPACE_TOKEN"):
                    with self._auth_lock:
                        if generation == self.session_generation:
                            self._token = None
                            self._invalidate_web(generation)
                    if read and retry:
                        continue
                raise ISpaceError(f"{fn}: {redact(str(d.get('message')), tok)}")
            return redact(d, tok)

    def get_html(self, path: str, **params) -> str:
        page, _, _ = self._get_html_session(path, **params)
        return page

    def _get_html_session(self, path: str, **params):
        site_path = urlparse(self.site_url).path.rstrip("/")
        if site_path and path.startswith("/") and not path.startswith(("//", site_path + "/")):
            path = path.lstrip("/")
        url = self._local_url(f"{self.site_url}/", path)

        def request(sesskey, session):
            target, query = url, params or None
            for hop in range(7):
                r = self._request("GET", target, params=query, session=session)
                if r.status_code in (401, 403) or _login_page(r.text):
                    raise self._web_expired()
                if r.status_code in _REDIRECTS and r.headers.get("Location"):
                    target = self._local_url(str(r.url), r.headers["Location"])
                    if urlparse(target).path.endswith("/login/index.php"):
                        raise self._web_expired()
                    if r.status_code in _GET_REDIRECTS:
                        if hop == 6:
                            raise ISpaceError("iSpace page redirected too many times.")
                        query = None
                        continue
                return r.raise_for_status().text, sesskey, session

        try:
            return self._web_request(request, True)
        except httpx.HTTPStatusError as e:
            raise ISpaceError(f"GET {urlparse(url).path} refused (HTTP {e.response.status_code}).") from None
        except httpx.HTTPError as e:
            raise ISpaceError(f"GET failed ({type(e).__name__})") from None

    def _remember_site(self, info: dict) -> None:
        try:
            self._uid = int(info["userid"])
        except (TypeError, ValueError, KeyError):
            raise ISpaceError("iSpace site info did not identify the signed-in user.") from None
        self._remember_version(info)
        if info.get("fullname"):
            self._fullname = info.get("fullname")

    def _remember_version(self, info: dict) -> None:
        build = str(info.get("moodleversion") or info.get("version") or "").split(".", 1)[0]
        if re.fullmatch(r"[0-9]{10}", build):
            self.moodle_version = int(build)

    # ---- high-level ----
    def userid(self) -> int:
        with self._auth_lock:
            return self._user_id()

    def _user_id(self) -> int:
        if self._uid is not None:
            return self._uid
        try:
            self._remember_site(self.call("core_webservice_get_site_info"))
            return self._uid
        except ISpaceError as e:
            if self._ws_mode() or not _method_missing(e):
                raise
        dash = self.get_html("/my/")
        cfg = re.search(r"\bM\.cfg\s*=\s*\{(.*?)\}(?:\s*;|\s*</script>|\s*$)", dash, re.S)
        uid = re.search(r"""(?:["']userid["']|\buserid)\s*:\s*(\d+)\b""", cfg.group(1)) if cfg else None
        if uid and int(uid.group(1)) > 0:
            self._uid = int(uid.group(1))
            return self._uid
        user_elements = html_parse.extract_elements(
            dash, predicate=lambda attrs: "data-user-id" in attrs or "data-userid" in attrs)
        for element in user_elements:
            value = element.attrs.get("data-user-id") or element.attrs.get("data-userid") or ""
            if value.isdecimal() and int(value) > 0:
                self._uid = int(value)
                return self._uid
        menus = html_parse.extract_elements(dash, predicate=lambda attrs: _has_class(attrs, "usermenu")
                                            or attrs.get("id") == "user-menu"
                                            or attrs.get("data-region") in ("user-menu", "usermenu"))
        for source in [*(menu.inner_html for menu in menus), dash]:
            for link in html_parse.parse_links(source):
                href = link.get("href", "")
                if not _url_matches(href, "profile.php"):
                    continue
                try:
                    u = urlparse(self._local_url(f"{self.site_url}/", href))
                except ISpaceError:
                    continue
                value = parse_qs(u.query).get("id", [""])[0]
                if u.path.endswith("/user/profile.php") and value.isdecimal() and int(value) > 0:
                    self._uid = int(value)
                    return self._uid
        raise ISpaceError("Could not determine Moodle user id.")

    def site_info(self) -> dict:
        with self._auth_lock:
            return self._site_info()

    def _site_info(self) -> dict:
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
        self._remember_version(pub)
        fullname = self._fullname
        try:
            users = self.ajax("core_user_get_users_by_field", {"field": "id", "values": [uid]}) or []
            if users:
                fullname = users[0].get("fullname") or fullname
                self._fullname = fullname
        except ISpaceError:
            pass
        return {"sitename": pub.get("sitename") or "iSpace", "fullname": fullname, "userid": uid,
                "release": pub.get("moodlerelease") or pub.get("release") or pub.get("version"),
                "functions": [], "auth": "web"}

    def courses(self) -> list[dict]:
        return self._cached(("courses", self._ws_mode()), self._fetch_courses)

    def _fetch_courses(self) -> list[dict]:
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
        cid = int(courseid)

        def fetch():
            with self._auth_lock:
                generation = self.session_generation
            raw = self.ajax("core_courseformat_get_state", {"courseid": cid})
            try:
                state = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError:
                state = None
            if not isinstance(state, dict):
                raise ISpaceError(f"Course {cid}: invalid course state response.")
            with self._auth_lock:
                if generation == self.session_generation and self.moodle_version is None:
                    self.moodle_version = MOODLE_4_0
            return state

        return self._cached(("course_state", cid), fetch)

    def _course_states_map(self, courseids) -> dict[int, dict | ISpaceError]:
        def fetch(cid):
            try:
                return self._course_state(cid)
            except ISpaceError as e:
                return e

        ids = list(dict.fromkeys(map(int, courseids)))
        with ThreadPoolExecutor(max_workers=4) as pool:
            return dict(zip(ids, pool.map(fetch, ids)))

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
                    try:
                        mod["files"] = self._folder_files(cm["url"])
                    except ISpaceError as e:
                        mod["files_error"] = str(e)
                mods.append(mod)
            out.append({"section": s.get("title") or s.get("rawtitle") or f"Section {s.get('number')}",
                        "modules": mods})
        return out

    def _folder_files(self, folder_url: str) -> list[dict]:
        url = self._local_url(f"{self.site_url}/", folder_url)
        return self._file_links(self.get_html(url), url)

    def _file_links(self, source: str, base: str, component: str = "") -> list[dict]:
        files = []
        for link in html_parse.parse_links(source):
            href = link.get("href", "")
            if _url_matches(href, "pluginfile.php") and (not component or component in href):
                url = self._local_url(base, href)
                name = link["text"] or unquote(urlparse(url).path.rsplit("/", 1)[-1])
                files.append({"filename": name, "filesize": None, "fileurl": url})
        return files

    def assignments(self, courseids=None) -> list[dict]:
        ids = list(map(int, courseids)) if courseids else []
        courses = None
        if not ids:
            courses = self.courses()
            ids = [c["id"] for c in courses]
        ids = list(dict.fromkeys(ids))
        try:
            payload = self.call("mod_assign_get_assignments", courseids=ids)
            if isinstance(payload, dict) and "courses" in payload:
                return _assignment_rows(payload, web=not self._ws_mode())
        except ISpaceError as e:
            if self._ws_mode() or not _method_missing(e):
                raise
        if courses is None:
            courses = self.courses()
        names = {c["id"]: c["fullname"] for c in courses}
        with ThreadPoolExecutor(max_workers=1) as pool:
            calendar = pool.submit(self._assign_dues_from_calendar)
            states = self._course_states_map(ids)
            due_by_cmid = calendar.result()
        failures = {cid: state for cid, state in states.items() if isinstance(state, ISpaceError)}
        if failures and (courseids or len(failures) == len(ids)):
            detail = "; ".join(f"{cid}: {error}" for cid, error in failures.items())
            raise ISpaceError(f"Could not read assignments for course(s) {detail}")
        rows = []
        for cid, state in states.items():
            if isinstance(state, ISpaceError):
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
        page_size = 50
        args = {"timesortfrom": now - 120 * 86400, "timesortto": now + 365 * 86400,
                "aftereventid": 0, "limitnum": page_size}
        out: dict[int, int] = {}
        seen = set()
        while True:
            try:
                data = self.ajax("core_calendar_get_action_events_by_timesort", args)
            except ISpaceError as e:
                if not seen and _method_missing(e):
                    return out
                raise
            events = (data or {}).get("events") or []
            for e in events:
                if e.get("modulename") != "assign" and e.get("component") != "mod_assign":
                    continue
                course_module = str(e.get("cmid") or "")
                if not course_module.isdecimal():
                    for url in ((e.get("action") or {}).get("url"), e.get("url")):
                        parsed = urlparse(html.unescape(url or ""))
                        if parsed.path.endswith("/mod/assign/view.php"):
                            course_module = parse_qs(parsed.query).get("id", [""])[0]
                            if course_module.isdecimal():
                                break
                cmid = int(course_module) if course_module.isdecimal() else 0
                if cmid and e.get("eventtype") in ("due", "gradingdue", None, ""):
                    ts = int(e.get("timesort") or e.get("timestart") or 0)
                    if ts and (cmid not in out or e.get("eventtype") == "due"):
                        out[cmid] = ts
            if len(events) < page_size:
                return out
            cursor = events[-1].get("id")
            if not cursor or cursor in seen:
                raise ISpaceError("iSpace calendar pagination did not advance.")
            seen.add(cursor)
            args = {**args, "aftereventid": cursor}

    def submission_status(self, assignid: int) -> dict:
        if self._ws_mode():
            payload = self.call("mod_assign_get_submission_status", assignid=int(assignid))
            if isinstance(payload, dict) and "lastattempt" in payload:
                return _submission_row(assignid, payload)
            raise ISpaceError("iSpace returned an invalid assignment submission status.")
        path = "/mod/assign/view.php"
        page = self.get_html(path, id=int(assignid))
        base = f"{self.site_url}{path}?id={int(assignid)}"
        labels = {"submission status": "status", "提交状态": "status", "提交狀態": "status",
                  "grading status": "graded_status", "评分状态": "graded_status", "評分狀態": "graded_status",
                  "last modified": "modified", "最后修改": "modified", "最後修改": "modified",
                  "file submissions": "files", "文件提交": "files", "檔案提交": "files",
                  "grade": "grade", "成绩": "grade", "成績": "grade",
                  "due date": "due", "截止日期": "due"}
        rows = {}
        for row in html_parse.extract_elements(page, "tr"):
            cells = html_parse.extract_elements(row.inner_html, {"th", "td"})
            if len(cells) >= 2:
                label = _strip_tags(cells[0].inner_html).rstrip(":：").strip().casefold()
                if label in labels:
                    rows.setdefault(labels[label], _strip_tags(cells[1].inner_html))
        rows = {k: v if v not in ("", "-") else None for k, v in rows.items()}
        raw = rows.get("status")
        status = raw
        if "status" not in rows:
            status = "new"
        elif raw:
            low = raw.casefold()
            if "draft" in low or "草稿" in raw:
                status = "draft"
            elif "no submission" in low or any(phrase in raw for phrase in ("未提交", "没有提交", "沒有提交")):
                status = "new"
            elif "submitted for grading" in low or "已提交" in raw:
                status = "submitted"
        files = self._file_links(page, base, "assignsubmission_file")
        if not files and rows.get("files"):
            fn = rows["files"]
            if "no file" not in fn.lower() and not any(phrase in fn for phrase in ("没有文件", "無檔案", "无文件")):
                files.append({"filename": fn, "filesize": None})
        intro = self._activity_intro(page)
        due = rows.get("due")
        if not due:
            date_blocks = html_parse.extract_elements(page, predicate=lambda attrs: _has_class(attrs, "activity-dates")
                                                        or attrs.get("data-region") in ("activity-dates", "activity-information"))
            for block in date_blocks:
                due_match = re.search(r"(?:^|\n)(?:Due(?: date)?|截止(?:日期|时间)?)\s*[:：]\s*([^\n]+)",
                                      html_to_text(block.inner_html), re.I)
                if due_match and due_match.group(1).strip() != "-":
                    due = due_match.group(1).strip()
                    break
        locked = ("submission is locked" in page.lower()
                  or any(word in (raw or "").lower() for word in ("locked", "锁定", "鎖定")))
        attachments = {f["fileurl"]: f for f in self._file_links(intro, base)}
        for file in self._file_links(page, base, "introattachment"):
            attachments.setdefault(file["fileurl"], file)
        return {"assignid": int(assignid), "status": status, "modified": rows.get("modified"),
                "graded_status": rows.get("graded_status"), "can_edit": "editsubmission" in page and not locked,
                "locked": locked, "files": files, "grade": rows.get("grade"), "due": due,
                "intro": html_to_text(intro), "attachments": list(attachments.values())}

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
        if not _same_origin(fileurl, self.site_url):
            raise ISpaceError("Refusing to download: iSpace origin required.")
        stream_token = self._ws_mode()
        return self._download_bytes(self._file_url(fileurl, stream_token), dest_dir, stream_token)

    def _file_url(self, url: str, stream_token: bool) -> str:
        u = urlparse(url)
        q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if k.lower() != "token"]
        if stream_token:
            q.append(("token", self.token()))
        return urlunparse(u._replace(query=urlencode(q)))

    def _download_bytes(self, url: str, dest_dir: str, stream_token: bool) -> dict:
        dest = Path(dest_dir).expanduser() if dest_dir else Path.home() / "Downloads" / "ispace"

        def download(_sesskey, session):
            target = url
            for hop in range(7):
                r = self._request("GET", target, session=session, stream=True)
                try:
                    with closing(r):
                        next_url = self._download_redirect(r, stream_token)
                        if next_url is None:
                            name = unquote(urlparse(str(r.url)).path.rsplit("/", 1)[-1])
                            dest.mkdir(parents=True, exist_ok=True)
                            return self._write_download(dest, sanitize_filename(name, "download"), r)
                finally:
                    # Release the connection before taking the auth lock.
                    self._merge_web_cookies(session, r)
                if hop == 6:
                    raise ISpaceError("Download redirected too many times.")
                target = next_url

        try:
            if not stream_token:
                return self._web_request(download, True)
            try:
                return download(None, None)
            except httpx.TransportError:
                return download(None, None)
        except (httpx.HTTPError, OSError) as e:
            raise ISpaceError(f"Download failed ({type(e).__name__}).") from None

    def _download_redirect(self, response: httpx.Response, stream_token: bool) -> str | None:
        base = str(response.url)
        status = response.status_code
        location = response.headers.get("Location")
        if status in _REDIRECTS and location:
            target = self._local_url(base, location)
            if not stream_token and urlparse(target).path.endswith("/login/index.php"):
                raise self._web_expired()
            return target
        if not stream_token and status in (401, 403):
            raise self._web_expired()
        ctype = response.headers.get("content-type", "").lower()
        if status != 200 or "json" in ctype:
            raise ISpaceError(f"Download refused by the server (HTTP {status}).")
        disposition = response.headers.get("content-disposition", "").lower()
        if (not stream_token and not disposition.startswith("attachment")
                and ("html" in ctype or response.is_stream_consumed and (not ctype or ctype.startswith("text/")))):
            response.read()
            if _login_page(response.text):
                raise self._web_expired()
        if "html" not in ctype or disposition.startswith("attachment") or _url_matches(base, "pluginfile.php"):
            return None
        response.read()
        href = next((link["href"] for link in html_parse.parse_links(response.text)
                     if _url_matches(link.get("href", ""), "pluginfile.php")), None)
        if not href:
            raise ISpaceError("Download refused by the server (got HTML instead of a file).")
        return self._file_url(self._local_url(base, href), stream_token)

    @staticmethod
    def _write_download(dest: Path, name: str, response: httpx.Response) -> dict:
        filename = Path(name)
        for i in count():
            target = dest / (f"{filename.stem} ({i}){filename.suffix}" if i else name)
            try:
                file = open_exclusive_binary(target)
            except FileExistsError:
                continue
            try:
                with file:
                    size = sum(file.write(chunk) for chunk in response.iter_bytes())
            except BaseException:
                target.unlink(missing_ok=True)
                raise
            return {"path": str(target), "bytes": size}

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
                    r = self._write_post(f"{self.site_url}/webservice/upload.php", files={"file_1": (p.name, fh)},
                                         data={"token": self.token(), "filearea": "draft", "itemid": str(itemid)})
                    itemid = r.raise_for_status().json()[0]["itemid"]
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, OSError):
            raise ISpaceError("Upload failed.") from None
        warn = self._call_ws("mod_assign_save_submission", assignmentid=int(assignid),
                             plugindata={"files_filemanager": itemid})
        if warn:
            raise ISpaceError(f"save_submission returned warnings: {json.dumps(warn)[:300]}")
        return self._saved_submission(assignid, paths)

    def _saved_submission(self, assignid: int, paths: list[Path]) -> dict:
        status = self.submission_status(assignid).get("status")
        if status == "submitted":
            note = "Warning: Moodle reports the assignment is already submitted for grading. The assignment may have drafts disabled."
        elif status == "draft":
            note = "Saved as a draft; not yet submitted for grading."
        elif status == "new":
            raise ISpaceError("Moodle still reports no submission after saving.")
        else:
            note = "Save requested. Moodle did not confirm a draft or submitted status."
        return {"saved": status in ("draft", "submitted"), "assignid": int(assignid), "files": [p.name for p in paths],
                "status": status, "note": note}

    def _check_form_post(self, response: httpx.Response) -> None:
        if response.status_code in _GET_REDIRECTS and response.headers.get("Location"):
            url = self._local_url(str(response.url), response.headers["Location"])
            if not urlparse(url).path.endswith("/login/index.php"):
                return
        elif response.is_success and not _login_page(response.text):
            file_picker = any(attrs.get("name") == "files_filemanager" for attrs in html_parse.parse_inputs(response.text))
            if not file_picker or not html_parse.extract_elements(
                    response.text, predicate=lambda attrs: _has_class(attrs, "alert-danger", "ferror", "invalid-feedback")):
                return
        raise ISpaceError("iSpace did not accept the assignment form.")

    def _upload_web(self, cmid: int, paths: list[Path]) -> dict:
        """Web mode assignid is the course-module id (mod/assign/view.php?id=)."""
        path = "/mod/assign/view.php"
        html_page, session_key, session = self._get_html_session(path, id=cmid, action="editsubmission")
        for form in html_parse.parse_forms(html_page):
            hidden = _hidden_fields(form)
            if "files_filemanager" in hidden:
                break
        else:
            raise ISpaceError("Submission form has no file picker (assignment may be locked or closed).")
        itemid = hidden["files_filemanager"]
        if not itemid.isdecimal():
            raise ISpaceError("Could not find draft itemid on the submission form.")
        base = f"{self.site_url}{path}?id={cmid}&action=editsubmission"
        action = self._local_url(base, form["action"] or path)
        sesskey = hidden.get("sesskey") or self._extract_sesskey(html_page) or session_key
        client_m = re.search(r'"client_id"\s*:\s*"(\w+)"', html_page)
        client_id = client_m.group(1) if client_m else ""
        ctx_m = re.search(r'"context"\s*:\s*\{\s*"id"\s*:\s*(\d+)', html_page)
        ctx_id = ctx_m.group(1) if ctx_m else ""
        repos_m = re.search(r'"repositories"\s*:\s*', html_page)
        try:
            repos = json.JSONDecoder().raw_decode(html_page, repos_m.end())[0] if repos_m else {}
            repo_id = next(str(v["id"]) for v in repos.values() if v.get("type") == "upload")
        except StopIteration:
            raise ISpaceError("Upload repository is not available on this assignment.") from None
        except (AttributeError, KeyError, ValueError, TypeError) as e:
            raise ISpaceError(f"Could not parse file picker ({type(e).__name__}).") from None
        author_m = re.search(r'"author"\s*:\s*"([^"]*)"', html_page)
        author = html.unescape(author_m.group(1)) if author_m else ""
        try:
            for p in paths:
                with open(p, "rb") as fh:
                    r = self._write_post(f"{self.site_url}/repository/repository_ajax.php", session=session,
                                         params={"action": "upload"},
                                         data={"repo_id": repo_id, "title": p.name, "ctx_id": ctx_id, "itemid": itemid,
                                               "env": "filemanager", "sesskey": sesskey, "client_id": client_id,
                                               "savepath": "/", "author": author},
                                         files={"repo_upload_file": (p.name, fh)})
                    body = r.raise_for_status().json()
                if isinstance(body, dict) and body.get("error"):
                    raise ISpaceError(f"Upload failed: {redact(str(body['error']), sesskey or '')}")
        except (httpx.HTTPError, ValueError, OSError):
            raise ISpaceError("Upload failed.") from None
        hidden.setdefault("_qf__mod_assign_submission_form", "1")
        hidden.update({"id": str(cmid), "action": "savesubmission", "sesskey": sesskey, "files_filemanager": itemid})
        _include_submission_statement(form, hidden)
        try:
            self._check_form_post(self._write_post(action, session=session, data=hidden))
        except httpx.HTTPError as e:
            raise ISpaceError(f"save_submission failed ({type(e).__name__}).") from None
        return self._saved_submission(cmid, paths)

    def submit_for_grading(self, assignid: int) -> dict:
        if self._ws_mode():
            warn = self._call_ws("mod_assign_submit_for_grading", assignmentid=int(assignid),
                                 acceptsubmissionstatement=1)
            if warn:
                raise ISpaceError(f"submit_for_grading returned warnings: {json.dumps(warn)[:300]}")
            return {"submitted": True, "assignid": int(assignid)}
        cmid = int(assignid)
        path = "/mod/assign/view.php"
        page, sesskey, session = self._get_html_session(path, id=cmid, action="submit")
        for form in html_parse.parse_forms(page):
            data = _hidden_fields(form)
            names = {control.attrs.get("name", "") for control in form["controls"]}
            query_action = parse_qs(urlparse(form["action"]).query).get("action", [""])[0]
            if (data.get("action") == "confirmsubmit" or query_action == "confirmsubmit"
                    or "submissionstatement" in names or any(n.startswith("_qf__mod_assign_confirm") for n in names)):
                break
        else:
            raise ISpaceError("Could not find the submission confirmation form.")
        action = self._local_url(f"{self.site_url}{path}?id={cmid}&action=submit", form["action"] or path)
        data.setdefault("id", str(cmid))
        data.setdefault("action", "confirmsubmit")
        data.setdefault("sesskey", self._extract_sesskey(page) or sesskey)
        _include_submission_statement(form, data)
        for control in form["controls"]:
            attrs = control.attrs
            name = attrs.get("name")
            if "disabled" in attrs:
                continue
            if name == "submitbutton":
                data.setdefault(name, attrs.get("value") or control.text or "Continue")
        try:
            self._check_form_post(self._write_post(action, session=session, data=data))
        except httpx.HTTPError as e:
            raise ISpaceError(f"submit_for_grading failed ({type(e).__name__}).") from None
        if self.submission_status(cmid).get("status") != "submitted":
            raise ISpaceError("submit_for_grading did not result in a submitted status.")
        return {"submitted": True, "assignid": cmid}

    # ---- pages used when the AJAX service does not expose the mobile webservice ----
    @staticmethod
    def _activity_intro(page: str) -> str:
        blocks = html_parse.extract_elements(page, predicate=lambda attrs: attrs.get("id") == "intro")
        if not blocks:
            blocks = html_parse.extract_elements(page, predicate=lambda attrs: _has_class(attrs, "activity-description")
                                                 or attrs.get("data-region") == "activity-description")
        return blocks[0].inner_html if blocks else ""

    def forum_posts(self, cmid: int, course_name: str | None = None, max_chars: int = 2000,
                    limit: int = 20) -> list[dict]:
        """Scrape a forum description and the posts in up to limit discussions."""
        path = "/mod/forum/view.php"
        page = self.get_html(path, id=int(cmid))
        lists = html_parse.extract_elements(page, predicate=lambda attrs: (
            attrs.get("id", "").startswith("discussion-list") or attrs.get("data-cmid") == str(cmid))
            and bool(attrs.get("data-name")))
        forum_name = lists[0].attrs["data-name"] if lists else None
        posts = []
        intro = html_to_text(self._activity_intro(page))
        boilerplate = {"general news and announcements", "常规新闻和公告", "常規新聞和公告"}
        if intro and intro.strip(" .。").casefold() not in boilerplate:
            posts.append({"id": int(cmid), "discussion": 0, "course": course_name, "forum": forum_name,
                          "title": forum_name or "Forum notice", "author": None, "date": None, "timestamp": None,
                          "ts": 0, "text": intro[:max_chars or None]})

        discussions = {}
        for link in html_parse.parse_links(page):
            href = link.get("href", "")
            u = urlparse(href)
            disc = parse_qs(u.query).get("d", [""])[0]
            if u.path.rsplit("/", 1)[-1] == "discuss.php" and disc.isdecimal():
                discussions.setdefault(int(disc), (href, link["text"]))
        base = f"{self.site_url}{path}"
        for disc, (href, title) in list(discussions.items())[:max(0, int(limit))]:
            url = urlparse(self._local_url(base, href))
            discussion = urlunparse(url._replace(query=urlencode({"d": disc}), fragment=""))
            posts.extend(self._discussion_posts(discussion, disc, title, course_name, forum_name, max_chars))
        return posts

    def _discussion_posts(self, url, disc, title, course, forum, max_chars):
        posts, seen, parents = [], set(), set()
        anonymous = count(1)
        pending = [url]
        while pending:
            dpage = self.get_html(pending.pop())
            containers = html_parse.extract_elements(dpage, predicate=lambda attrs: (
                attrs.get("data-region") == "post" or _has_class(attrs, "forum-post-container")))
            if not containers:
                containers = html_parse.extract_elements(dpage, predicate=lambda attrs: (
                    "data-post-id" in attrs or _has_class(attrs, "forumpost", "forum-post")))
            blocks = [(element.attrs, element.inner_html) for element in containers] or [({}, dpage)]
            for attrs, block in blocks:
                post_id = attrs.get("data-post-id") or attrs.get("id", "").removeprefix("p")
                core = html_parse.extract_elements(block, predicate=lambda a: (
                    a.get("data-region-content") == "forum-post-core"))
                primary = core[0].inner_html if core else block
                bodies = html_parse.extract_elements(primary, predicate=lambda a: (
                    _has_class(a, "post-content-container", "posting", "post-content")
                    or a.get("id", "").startswith("post-content-")))
                if not bodies:
                    # Moodle's threaded layout links replies to a page with their complete body.
                    if post_id.isdecimal() and post_id not in parents:
                        for link in html_parse.parse_links(primary):
                            href = link.get("href", "")
                            params = parse_qs(urlparse(href).query)
                            if params.get("d") == [str(disc)] and params.get("parent") == [post_id]:
                                target = urlparse(self._local_url(url, href))
                                if target.path == urlparse(url).path:
                                    parents.add(post_id)
                                    pending.append(urlunparse(target._replace(
                                        query=urlencode({"d": disc, "parent": post_id}), fragment="")))
                                    break
                    continue
                body_id = bodies[0].attrs.get("id", "").removeprefix("post-content-")
                if not post_id.isdecimal():
                    post_id = body_id
                pid = int(post_id) if post_id.isdecimal() else (-next(anonymous) if containers else disc)
                if pid in seen:
                    continue
                seen.add(pid)
                posts.append(self._forum_post(primary, bodies[0].inner_html, pid, disc, title, course, forum, max_chars))
        return posts

    @staticmethod
    def _forum_post(block, body, pid, disc, title, course, forum, max_chars):
        headings = html_parse.extract_elements(block, predicate=lambda attrs: (
            attrs.get("data-region-content") == "forum-post-core-subject"
            or _has_class(attrs, "discussionname", "subject", "post-subject")))
        subject = _strip_tags(headings[0].inner_html) if headings else title
        headers = html_parse.extract_elements(block, "header")
        header = headers[0].inner_html if headers else block
        authors = html_parse.extract_elements(header, predicate=lambda attrs: (
            _has_class(attrs, "author", "post-author") or attrs.get("data-region") == "author"
            or attrs.get("data-region-content") == "forum-post-core-author"))
        links = html_parse.parse_links(authors[0].inner_html if authors else header)
        author = next((link["text"] for link in links if link["text"] and (
            "/user/" in link.get("href", "") or link.get("rel") == "author")), None)
        if not author and authors:
            author = _strip_tags(authors[0].inner_html) or None
        times = html_parse.extract_elements(header, "time", lambda attrs: (
            "datetime" in attrs or "data-timestamp" in attrs))
        timestamp, ts = None, 0
        if times:
            attrs = times[0].attrs
            try:
                if attrs.get("datetime"):
                    date = datetime.fromisoformat(normalize_iso8601(attrs["datetime"]))
                    if date.tzinfo is None:
                        date = date.replace(tzinfo=TZ)
                else:
                    date = datetime.fromtimestamp(int(attrs["data-timestamp"]), TZ)
                timestamp, ts = date.isoformat(), int(date.timestamp())
            except (ValueError, OverflowError, OSError):
                pass
        return {"id": pid, "discussion": disc, "course": course, "forum": forum, "title": subject,
                "author": author, "date": fmt_time(ts), "timestamp": timestamp, "ts": ts,
                "text": html_to_text(body)[:max_chars or None]}

    def page_text(self, cmid: int, course_name: str | None = None, name: str = "", max_chars: int = 2000) -> dict | None:
        page = self.get_html("/mod/page/view.php", id=int(cmid))
        boxes = html_parse.extract_elements(page, predicate=lambda attrs: _has_class(attrs, "generalbox")
                                            and _has_class(attrs, "box"))
        body = [box for box in boxes if box.attrs.get("id") != "intro"]
        if body:
            boxes = body
        if not boxes:
            boxes = html_parse.extract_elements(page, predicate=lambda attrs: attrs.get("role") == "main"
                                                or attrs.get("id") == "region-main")
        text = "\n".join(filter(None, (html_to_text(box.inner_html) for box in boxes)))
        if not text:
            return None
        return {"id": int(cmid), "course": course_name, "kind": "page", "name": name or f"page-{cmid}",
                "date": None, "ts": 0, "text": text[:max_chars or None]}

    def label_texts(self, courseid: int, course_name: str | None = None, max_chars: int = 2000) -> list[dict]:
        state = self._course_state(courseid)
        if not any(cm.get("module") == "label" and cm.get("uservisible", True) for cm in state.get("cm") or []):
            return []
        return [row for row in self.course_page_texts(courseid, course_name, max_chars, _state=state)
                if row["kind"] == "label"]

    def course_page_texts(self, courseid: int, course_name: str | None = None, max_chars: int = 2000,
                          *, _state: dict | None = None) -> list[dict]:
        state = self._course_state(courseid) if _state is None else _state
        page = self.get_html("/course/view.php", id=int(courseid))
        labels = {f"module-{cm['id']}": cm for cm in state.get("cm") or []
                  if cm.get("module") == "label" and cm.get("uservisible", True)}
        sections = {str(s["number"]): s for s in state.get("section") or [] if s.get("number") is not None}
        sections_by_id = {str(s["id"]): s for s in sections.values()}
        blocks = html_parse.extract_elements(page, predicate=lambda attrs: (
            attrs.get("id") in labels or bool(re.fullmatch(r"section-\d+", attrs.get("id", "")))
            or attrs.get("data-for") == "section" and bool(attrs.get("data-id"))))
        out = []
        for block in blocks:
            bid = block.attrs.get("id", "")
            if bid in labels:
                cm = labels[bid]
                activities = html_parse.extract_elements(block.inner_html, predicate=lambda attrs: (
                    _has_class(attrs, "contentwithoutlink", "activity-description")))
                text = html_to_text(activities[0].inner_html if activities else block.inner_html)
                ref, ts = int(cm["id"]), int(cm.get("timemodified") or 0)
                kind, name = "label", cm.get("name") or f"label-{ref}"
            else:
                summaries = html_parse.extract_elements(block.inner_html, predicate=lambda attrs: (
                    _has_class(attrs, "summary", "summarytext", "section-summary")
                    or attrs.get("data-for") == "section_summary"))
                if not summaries:
                    continue
                sec = sections_by_id.get(block.attrs.get("data-id")) or sections.get(bid.removeprefix("section-"), {})
                ref = sec.get("id") or block.attrs.get("data-id") or bid.removeprefix("section-")
                if str(ref).isdecimal():
                    ref = int(ref)
                headings = html_parse.extract_elements(block.inner_html, {"h2", "h3", "h4"})
                heading = _strip_tags(headings[0].inner_html) if headings else ""
                kind, ts = "section", 0
                name = _strip_tags(sec.get("title") or sec.get("rawtitle")) or heading or f"Section {ref}"
                text = html_to_text(summaries[0].inner_html)
            if text:
                out.append({"id": ref, "course": course_name, "kind": kind, "name": name,
                            "date": fmt_time(ts), "ts": ts, "text": text[:max_chars or None]})
        return out

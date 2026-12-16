"""Pure-stdlib XMUM CAS & Academic Portal HTTP client and attendance check-in engine."""
from __future__ import annotations

import datetime as _dt
import http.cookiejar
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from .cas_rsa import encrypt_cas_password

CAS_BASE_URL = "https://cas.xmu.edu.my/lyuapServer"
ACAD_BASE_URL = "https://acad.xmu.edu.my"
ACAD_SHIRO_CAS_URL = f"{ACAD_BASE_URL}/pc/shiro-cas"
ACAD_TRY_LOGIN_URL = f"{ACAD_BASE_URL}/pc/tryLoginUserInfo"
PORTAL_ATTENDANCE_URL = f"{ACAD_BASE_URL}/pc/#/ly-cea-mlxyjw-jxgc-ktkq/student/myAttendance?index=grd"

# Desktop Chrome UA avoids nginx 301 redirect from /pc/* to /mobile/*
DESKTOP_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

MYT_TZ = _dt.timezone(_dt.timedelta(hours=8))


class AuthError(Exception):
    """Raised when CAS rejects student credentials."""

    code = "ACAD_INVALID_LOGIN"

    def __init__(self, message: str, cas_code: str = "") -> None:
        super().__init__(message)
        self.cas_code = str(cas_code or "").strip().upper()


_CAS_AUTH_MESSAGES = {
    "PASSERROR": "CAS rejected your password for this Student ID. Update your password to continue.",
    "NOUSER": "XMUM CAS did not recognize this Student ID. Check your Student ID and password.",
    "USERLOCK": "Your XMUM CAS account is temporarily locked. Unlock or reset your CAS password first, then update it here.",
    "USERDISABLED": "Your XMUM CAS account is disabled. Contact XMUM IT or academic support before signing in.",
}


class PortalError(Exception):
    """Raised on network or Academic Portal protocol errors."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def build_ssl_context() -> ssl.SSLContext:
    """Use bundled certifi CA bundle if available (critical for PyInstaller builds)."""
    try:
        import certifi  # type: ignore

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def get_kl_now(now: Optional[_dt.datetime] = None) -> tuple[str, str, int, int]:
    """Return (date_iso, hhmm, year, month) in Malaysia Time (UTC+8)."""
    dt = now or _dt.datetime.now(MYT_TZ)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=MYT_TZ)
    else:
        dt = dt.astimezone(MYT_TZ)
    return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M"), dt.year, dt.month


def infer_semester_id(now: Optional[_dt.datetime] = None) -> str:
    _, _, year, month = get_kl_now(now)
    if month >= 9:
        return f"{year}/09"
    if month == 1:
        return f"{year - 1}/09"
    if month <= 3:
        return f"{year}/02"
    return f"{year}/04"


def get_status_code(row: Optional[Dict[str, Any]]) -> str:
    if not row:
        return ""
    a = str(row.get("attendanceStatus") or "").strip()
    s = str(row.get("signInStatus") or "").strip()
    if a == "1" or s == "1":
        return "1"
    if a != "":
        return a
    return s


def is_signed_in(row: Optional[Dict[str, Any]]) -> bool:
    return get_status_code(row) == "1"


def _is_truthy_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    return str(val or "").strip().lower() in ("1", "true", "yes", "y")


def is_class_ended(
    row: Optional[Dict[str, Any]],
    *,
    now: Optional[_dt.datetime] = None,
    today_iso: Optional[str] = None,
    now_hhmm: Optional[str] = None,
) -> bool:
    """Return True if the portal marked the class ended or its scheduled window has passed."""
    if not row:
        return False
    if str(row.get("studentCourseSign") or "").strip() == "2":
        return True
    if _is_truthy_flag(row.get("isEnd")):
        return True

    arrange_date = str(row.get("arrangeDate") or "").strip()[:10]
    has_explicit_time = (now is not None) or (today_iso is not None) or (now_hhmm is not None)
    if not has_explicit_time and not arrange_date:
        return False

    cur_date, cur_hhmm, _, _ = get_kl_now(now)
    ref_date = str(today_iso or cur_date).strip()[:10]
    ref_hhmm = str(now_hhmm or cur_hhmm).strip()

    if arrange_date and ref_date:
        if arrange_date < ref_date:
            return True
        if arrange_date > ref_date:
            return False

    end_m = _to_minutes(row.get("endClassTime") or row.get("endTime") or "")
    now_m = _to_minutes(ref_hhmm)
    if end_m >= 0 and now_m >= 0 and now_m > (end_m + 5):
        return True
    return False


def is_open_for_student(
    row: Optional[Dict[str, Any]],
    *,
    now: Optional[_dt.datetime] = None,
    today_iso: Optional[str] = None,
    now_hhmm: Optional[str] = None,
) -> bool:
    if not row or not row.get("settingId"):
        return False
    st = get_status_code(row)
    if st in ("1", "2"):
        return False
    if _is_truthy_flag(row.get("teacherMarkedAbsentLocked")):
        return False
    if is_class_ended(row, now=now, today_iso=today_iso, now_hhmm=now_hhmm):
        return False
    arrange_date = str(row.get("arrangeDate") or "").strip()[:10]
    if arrange_date:
        ref_date = str(today_iso or get_kl_now(now)[0]).strip()[:10]
        if ref_date and arrange_date > ref_date:
            return False
    return True


def prioritize_open_classes(
    open_classes: List[Dict[str, Any]],
    now_hhmm: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Order open classes so currently in-progress sessions (latest start first) come before earlier/stale ones."""
    items = list(open_classes or [])
    if len(items) <= 1:
        return items
    ref_hhmm = now_hhmm if now_hhmm is not None else get_kl_now()[1]
    now_m = _to_minutes(ref_hhmm)
    if now_m < 0:
        return items

    def _sort_key(indexed: tuple[int, Dict[str, Any]]) -> tuple[int, int, int]:
        idx, cls = indexed
        start_m = _to_minutes(cls.get("startClassTime") or cls.get("startTime") or "")
        end_m = _to_minutes(cls.get("endClassTime") or cls.get("endTime") or "")
        if start_m >= 0 and end_m >= 0:
            if start_m <= now_m <= end_m:
                # Currently in progress: prefer the most recently started class (e.g. 12:00 over 10:00 at 12:00)
                return (0, -start_m, idx)
            if now_m < start_m:
                # Opened slightly early before class starts: prefer the soonest starting class
                return (1, start_m, idx)
            # Past endClassTime (within grace): prefer the most recently ended class
            return (2, -end_m, idx)
        return (3, 0, idx)

    return [cls for _, cls in sorted(enumerate(items), key=_sort_key)]


def select_open_classes(
    classes: Optional[List[Dict[str, Any]]],
    *,
    now: Optional[_dt.datetime] = None,
    today_iso: Optional[str] = None,
    now_hhmm: Optional[str] = None,
    target_setting_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Filter classes currently open for check-in, optionally narrow to target_setting_id, and prioritize active ones."""
    open_list = [
        c
        for c in (classes or [])
        if is_open_for_student(c, now=now, today_iso=today_iso, now_hhmm=now_hhmm)
    ]
    clean_target = str(target_setting_id or "").strip()
    if clean_target:
        matched = [c for c in open_list if str(c.get("settingId") or "").strip() == clean_target]
        if matched:
            open_list = matched
    ref_hhmm = now_hhmm if now_hhmm is not None else get_kl_now(now)[1]
    return prioritize_open_classes(open_list, now_hhmm=ref_hhmm)


def _to_minutes(hhmm: str) -> int:
    parts = str(hhmm or "").strip().split(":")
    if len(parts) < 2:
        return -1
    try:
        return int(parts[0]) * 60 + int(parts[1][:2])
    except ValueError:
        return -1


def is_class_active_now(cls: Dict[str, Any], now_hhmm: str) -> bool:
    now_m = _to_minutes(now_hhmm)
    start_m = _to_minutes(cls.get("startClassTime") or cls.get("startTime") or "")
    end_m = _to_minutes(cls.get("endClassTime") or cls.get("endTime") or "")
    if now_m < 0 or start_m < 0 or end_m < 0:
        return False
    return (start_m - 5) <= now_m <= (end_m + 5)


class HttpTransport:
    """Thin urllib wrapper with persistent CookieJar and optional mockability."""

    def __init__(self, timeout: float = 15.0):
        self.timeout = timeout
        self.cookie_jar = http.cookiejar.CookieJar()
        self.ctx = build_ssl_context()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=self.ctx),
            urllib.request.HTTPCookieProcessor(self.cookie_jar),
            _NoRedirectHandler(),
        )

    def request(
        self,
        url: str,
        method: str = "GET",
        headers: Optional[Dict[str, str]] = None,
        data: Optional[bytes] = None,
    ) -> tuple[int, Dict[str, str], bytes]:
        req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                status = getattr(resp, "status", 200)
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                body = resp.read()
                return status, resp_headers, body
        except urllib.error.HTTPError as err:
            resp_headers = {k.lower(): v for k, v in (err.headers.items() if err.headers else [])}
            body = err.read() if err.fp else b""
            return err.code, resp_headers, body
        except urllib.error.URLError as err:
            raise PortalError(f"Network error: {err.reason}") from err

    def get_cookie(self, name: str) -> str:
        for cookie in self.cookie_jar:
            if cookie.name == name and cookie.value and cookie.value != "deleteMe":
                return cookie.value
        return ""


def _set_latin1_header(headers: Dict[str, str], key: str, value: Any) -> None:
    if value is None or value == "":
        return
    s = str(value)
    if "\r" in s or "\n" in s:
        return
    try:
        s.encode("latin-1")
    except UnicodeEncodeError:
        return
    headers[key] = s


def login_cas_http(
    username: str,
    password: str,
    transport: Optional[HttpTransport] = None,
) -> Dict[str, Any]:
    """Authenticate against cas.xmu.edu.my and initialize an acad.xmu.edu.my session."""
    if not username or not password:
        raise AuthError("Missing Student ID or CAS password", cas_code="MISSING")

    tr = transport or HttpTransport()
    u = str(username).strip().upper()
    enc_pass = encrypt_cas_password(password)

    form = urllib.parse.urlencode(
        {
            "username": u,
            "password": enc_pass,
            "service": ACAD_SHIRO_CAS_URL,
            "loginType": "",
            "id": "",
            "code": "",
            "otpcode": "",
        }
    ).encode("utf-8")

    status, _, raw_body = tr.request(
        f"{CAS_BASE_URL}/v1/tickets",
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Requested-With": "XMLHttpRequest",
            "loginToken": "loginToken",
            "User-Agent": DESKTOP_USER_AGENT,
        },
        data=form,
    )

    try:
        ticket_json = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise PortalError(f"Invalid CAS response (HTTP {status})") from exc

    data_obj = ticket_json.get("data") if isinstance(ticket_json.get("data"), dict) else {}
    meta_obj = ticket_json.get("meta") if isinstance(ticket_json.get("meta"), dict) else {}
    raw_err_code = data_obj.get("code") or ticket_json.get("code") or meta_obj.get("code") or ""
    err_code = str(raw_err_code).strip().upper()
    if err_code in _CAS_AUTH_MESSAGES:
        raise AuthError(_CAS_AUTH_MESSAGES[err_code], cas_code=err_code)

    if status >= 400:
        raise PortalError(f"CAS login failed (HTTP {status})")

    ticket = ticket_json.get("ticket") or (
        ticket_json.get("data").get("ticket") if isinstance(ticket_json.get("data"), dict) else None
    )
    if not ticket:
        msg = (ticket_json.get("meta") or {}).get("message") or err_code or "CAS did not return a service ticket"
        raise PortalError(str(msg))

    # Step 2: Validate service ticket at shiro-cas (captures customsid cookie)
    shiro_status, shiro_headers, _ = tr.request(
        f"{ACAD_SHIRO_CAS_URL}?ticket={urllib.parse.quote(str(ticket))}",
        method="GET",
        headers={"User-Agent": DESKTOP_USER_AGENT},
    )
    loc = shiro_headers.get("location", "")
    if "cas.xmu.edu.my" in loc.lower():
        raise PortalError("CAS ticket validation redirected back to login")
    if shiro_status >= 400:
        raise PortalError(f"Academic Portal CAS validation failed (HTTP {shiro_status})")

    # Step 3: Call tryLoginUserInfo to mint Authorization JWT & user identity headers
    info_status, _, info_raw = tr.request(
        f"{ACAD_TRY_LOGIN_URL}?_t={int(time.time())}",
        method="POST",
        headers={
            "User-Agent": DESKTOP_USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "gatewayappid": "ly-cea-mlxyjwxt",
            "gatewayserviceid": "ly-cea-mlxyjwxt",
        },
        data=b"",
    )
    if info_status >= 400:
        raise PortalError(f"Academic Portal user info failed (HTTP {info_status})")

    try:
        info_json = json.loads(info_raw.decode("utf-8"))
    except Exception:
        info_json = {}

    d = info_json.get("data") if isinstance(info_json.get("data"), dict) else {}
    auth_token = tr.get_cookie("Authorization") or d.get("authorization") or d.get("tokenId") or d.get("accessToken") or ""
    if not auth_token:
        raise PortalError("Academic Portal session initialization failed (no Authorization token)")

    extra_headers: Dict[str, str] = {}
    _set_latin1_header(extra_headers, "loginuserid", d.get("userId"))
    _set_latin1_header(extra_headers, "loginusername", d.get("userName"))
    _set_latin1_header(extra_headers, "loginuserdepid", d.get("departmentId"))
    _set_latin1_header(extra_headers, "loginuserdepname", d.get("departmentName"))
    _set_latin1_header(extra_headers, "loginuserorgid", d.get("orgId"))

    return {
        "transport": tr,
        "auth_token": str(auth_token),
        "extra_headers": extra_headers,
    }


def acad_request(
    session: Dict[str, Any],
    api_path: str,
    method: str = "POST",
    body: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    sep = "&" if "?" in api_path else "?"
    url = f"{ACAD_BASE_URL}{api_path}{sep}_t={int(time.time() * 1000)}"
    headers = {
        "User-Agent": DESKTOP_USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Origin": ACAD_BASE_URL,
        "Referer": f"{ACAD_BASE_URL}/mobile/",
        "gatewayappid": "ly-cea-mlxyjw-mobile",
        "originflag": "1",
        "X-Requested-With": "XMLHttpRequest",
        "Authorization": session["auth_token"],
        **(session.get("extra_headers") or {}),
    }
    payload_bytes: Optional[bytes] = None
    if body is not None:
        headers["Content-Type"] = "application/json;charset=UTF-8"
        payload_bytes = json.dumps(body).encode("utf-8")

    tr: HttpTransport = session["transport"]
    status, resp_headers, raw = tr.request(url, method=method, headers=headers, data=payload_bytes)
    loc = resp_headers.get("location", "")
    if status in (301, 302, 401, 403) or "cas.xmu.edu.my" in loc.lower():
        raise PortalError(f"Academic session expired (HTTP {status})")
    if status >= 400:
        raise PortalError(f"Academic API HTTP {status} on {api_path}")

    try:
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise PortalError(f"Invalid JSON from {api_path}") from exc


def fetch_current_semester(session: Dict[str, Any], now: Optional[_dt.datetime] = None) -> str:
    try:
        res = acad_request(session, "/mobile/api/jwxt-jcsj/common/semester/selectXnXqListTy", method="GET")
        d = res.get("data")
        if isinstance(d, str) and d.strip():
            return d.strip()
        if isinstance(d, list) and d:
            today_iso, _, _, _ = get_kl_now(now)
            for row in d:
                if str(row.get("sfdqxq") or "") == "1" or row.get("sfdqxq") is True:
                    code = str(row.get("semester") or row.get("semesterId") or "").strip()
                    if code:
                        return code
            for row in d:
                start = str(row.get("ksrq") or "")[:10]
                end = str(row.get("jsrq") or "")[:10]
                if start and end and start <= today_iso <= end:
                    code = str(row.get("semester") or row.get("semesterId") or "").strip()
                    if code:
                        return code
    except Exception:
        pass
    return infer_semester_id(now)


def fetch_daily_classes(
    session: Dict[str, Any],
    date_iso: Optional[str] = None,
    semester_id: Optional[str] = None,
    now: Optional[_dt.datetime] = None,
) -> List[Dict[str, Any]]:
    target_date = date_iso or get_kl_now(now)[0]
    sem = semester_id or fetch_current_semester(session, now=now)
    res = acad_request(
        session,
        "/mobile/api/jwxt-ktkq/mobile/attendanceStudent/query/opt",
        method="POST",
        body={
            "pageNo": 1,
            "pageSize": 1000,
            "param": {
                "menuType": "4",
                "arrangeDate": target_date,
                "semesterId": sem,
            },
        },
    )
    meta = res.get("meta") if isinstance(res.get("meta"), dict) else {}
    if meta.get("success") is False:
        raise PortalError(str(meta.get("message") or "Academic API returned success=false"))
    status_code = meta.get("statusCode")
    if status_code not in (None, "", 200, "200"):
        raise PortalError(str(meta.get("message") or f"Academic API statusCode {status_code}"))
    data = res.get("data")
    if not isinstance(data, dict):
        raise PortalError("Academic API returned invalid data payload on attendance query/opt")
    records = data.get("records") or data.get("list") or data.get("rows") or []
    if not isinstance(records, list):
        raise PortalError("Academic API returned non-list records on attendance query/opt")
    normalized = []
    for raw in records:
        normalized.append(
            {
                "arrangeDate": str(raw.get("arrangeDate") or target_date).strip(),
                "courseCode": str(raw.get("courseCode") or "").strip(),
                "courseName": str(raw.get("courseName") or raw.get("openGroupName") or "").strip(),
                "roomName": str(raw.get("roomName") or raw.get("classroomName") or "").strip(),
                "roomNumber": str(raw.get("roomNumber") or raw.get("roomIdRanges") or "").strip(),
                "startClassTime": str(raw.get("startClassTime") or raw.get("startTime") or "").strip()[:5],
                "endClassTime": str(raw.get("endClassTime") or raw.get("endTime") or "").strip()[:5],
                "settingId": str(raw.get("settingId")) if raw.get("settingId") else None,
                "attendanceStatus": str(raw.get("attendanceStatus") or "").strip(),
                "signInStatus": str(raw.get("signInStatus") or "").strip(),
                "studentCourseSign": str(raw.get("studentCourseSign") or "").strip(),
                "isEnd": _is_truthy_flag(raw.get("isEnd")),
                "teacherMarkedAbsentLocked": _is_truthy_flag(raw.get("teacherMarkedAbsentLocked")),
            }
        )
    normalized.sort(key=lambda r: r["startClassTime"])
    return normalized


def is_submit_success(res: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(res, dict):
        return False
    meta = res.get("meta") if isinstance(res.get("meta"), dict) else {}
    if meta.get("success") is False or res.get("data") is False:
        return False
    return meta.get("success") is True or res.get("data") is True or int(meta.get("statusCode") or 0) == 200


def submit_attendance(
    session: Dict[str, Any],
    setting_id: str,
    room_number: str,
    student_id: str,
    code: str = "",
) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "menuType": "4",
        "settingId": str(setting_id),
        "roomNumber": str(room_number or ""),
        "studentId": str(student_id).strip().upper(),
        "attendanceStatus": "1",
        "modifySource": "2",
    }
    if code and str(code).strip():
        body["quickResponse"] = str(code).strip()
    return acad_request(
        session,
        "/mobile/api/jwxt-ktkq/mobile/attendanceStudent/updateStuAttendance",
        method="POST",
        body=body,
    )


def offset_date_iso(today_iso: str, delta_days: int) -> str:
    """Return ISO date shifted by delta_days (e.g., -1 Yesterday, +1 Tomorrow)."""
    base = _dt.date.fromisoformat(str(today_iso or get_kl_now()[0])[:10])
    return (base + _dt.timedelta(days=int(delta_days))).isoformat()


def fetch_classes_for_date(
    username: str,
    password: str,
    date_iso: Optional[str] = None,
    *,
    session: Optional[Dict[str, Any]] = None,
    semester_id: Optional[str] = None,
    login_fn: Optional[Callable[[str, str], Dict[str, Any]]] = None,
    now: Optional[_dt.datetime] = None,
) -> Dict[str, Any]:
    """Fetch classes for any date_iso, reusing session/semester when valid."""
    target_date = date_iso or get_kl_now(now)[0]
    auth_fn = login_fn or login_cas_http
    sess = session
    sem = semester_id

    if sess is None:
        sess = auth_fn(username, password)
        sem = sem or fetch_current_semester(sess, now=now)

    try:
        if not sem:
            sem = fetch_current_semester(sess, now=now)
        classes = fetch_daily_classes(sess, date_iso=target_date, semester_id=sem, now=now)
    except PortalError:
        if session is None:
            raise
        sess = auth_fn(username, password)
        sem = fetch_current_semester(sess, now=now)
        classes = fetch_daily_classes(sess, date_iso=target_date, semester_id=sem, now=now)

    return {
        "status": "status_only",
        "date_iso": target_date,
        "semester_id": sem,
        "classes": classes,
        "session": sess,
    }


def run_attendance_checkin(
    username: str,
    password: str,
    code: str = "",
    status_only: bool = False,
    login_fn: Optional[Callable[[str, str], Dict[str, Any]]] = None,
    now: Optional[_dt.datetime] = None,
    session: Optional[Dict[str, Any]] = None,
    semester_id: Optional[str] = None,
    date_iso: Optional[str] = None,
    prefetched: Optional[Dict[str, Any]] = None,
    target_setting_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Authenticate, check attendance for date_iso (default today), sign in if open, and verify confirmation."""
    today_iso, time_hhmm, _, _ = get_kl_now(now)
    target_date = date_iso or today_iso
    fetched = prefetched or fetch_classes_for_date(
        username,
        password,
        date_iso=target_date,
        session=session,
        semester_id=semester_id,
        login_fn=login_fn,
        now=now,
    )
    target_date = fetched.get("date_iso") or target_date
    sess = fetched["session"]
    sem = fetched["semester_id"]
    classes = fetched["classes"]

    if status_only:
        return fetched

    open_classes = select_open_classes(
        classes,
        today_iso=today_iso,
        now_hhmm=time_hhmm,
        target_setting_id=target_setting_id,
    )
    if not open_classes:
        active_signed = next((c for c in classes if is_class_active_now(c, time_hhmm) and is_signed_in(c)), None)
        if active_signed:
            return {
                "status": "already_signed_in",
                "date_iso": target_date,
                "semester_id": sem,
                "course": active_signed,
                "classes": classes,
                "session": sess,
            }
        return {
            "status": "none_open",
            "date_iso": target_date,
            "semester_id": sem,
            "classes": classes,
            "session": sess,
        }

    results = []
    for cls in open_classes:
        submit_res = None
        err_msg = ""
        try:
            submit_res = submit_attendance(
                sess,
                setting_id=cls["settingId"],
                room_number=cls.get("roomNumber") or "",
                student_id=username,
                code=code,
            )
        except Exception as exc:
            err_msg = str(exc)

        meta = (submit_res or {}).get("meta") if isinstance((submit_res or {}).get("meta"), dict) else {}
        results.append(
            {
                "courseCode": cls["courseCode"],
                "courseName": cls["courseName"],
                "roomName": cls["roomName"],
                "roomNumber": cls["roomNumber"],
                "settingId": cls["settingId"],
                "startClassTime": cls["startClassTime"],
                "endClassTime": cls["endClassTime"],
                "submitted": is_submit_success(submit_res),
                "verified": False,
                "message": str(meta.get("message") or err_msg or ""),
            }
        )

    try:
        refreshed = fetch_daily_classes(sess, date_iso=target_date, semester_id=sem, now=now)
    except Exception:
        refreshed = []

    for item in results:
        matched = next(
            (
                r
                for r in refreshed
                if (item["settingId"] and r.get("settingId") == item["settingId"])
                or (
                    r.get("courseCode")
                    and item["courseCode"]
                    and r["courseCode"] == item["courseCode"]
                    and r.get("startClassTime") == item["startClassTime"]
                )
            ),
            None,
        )
        if matched and is_signed_in(matched):
            item["verified"] = True

    succeeded = [r for r in results if r["submitted"] or r["verified"]]
    failed = [r for r in results if not r["submitted"] and not r["verified"]]
    any_ok = bool(succeeded)
    ordered_results = succeeded + failed
    first_fail = failed[0] if failed else None
    return {
        "status": "signed_in" if any_ok else "failed",
        "date_iso": target_date,
        "semester_id": sem,
        "results": ordered_results,
        "classes": refreshed or classes,
        "session": sess,
        "message": "" if any_ok else (first_fail["message"] if first_fail else ""),
    }

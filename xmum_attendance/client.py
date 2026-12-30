"""Pure-stdlib XMUM CAS & Academic Portal HTTP client and attendance check-in engine."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import datetime as _dt
import functools
import gzip
import http.client
import http.cookiejar
import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from ._platform import parse_hhmm_minutes as _parse_hhmm_minutes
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


@functools.lru_cache(maxsize=1)
def build_ssl_context() -> ssl.SSLContext:
    """Use bundled certifi CA bundle if available (cached once per process)."""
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


_OTHER_STATUS_NA = frozenset({"1", "2", "4", "5", "6"})
_PIN_ERROR_TOKENS = ("code", "pin", "验证码", "签到码", "口令")
_CLOSED_ERROR_TOKENS = (
    "has ended",
    "already ended",
    "attendance ended",
    "ended",
    "closed",
    "expired",
    "not started",
    "not start",
    "not open",
    "not begun",
    "can no longer sign in",
    "no longer sign in",
    "cannot sign in",
    "not applicable",
    "marked this attendance as absent",
    "已结束",
    "考勤已结束",
    "签到已结束",
    "已关闭",
    "已过期",
    "已超时",
    "未开始",
    "未发起",
    "尚未开始",
    "不能再签到",
    "不可签到",
    "标记为缺勤",
    "已停止",
)
_EXPLICIT_CLOSED_TOKENS = ("ended", "closed", "expired", "已结束", "已关闭", "已过期", "已停止")


def _is_truthy_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    return str(val or "").strip().lower() in ("1", "true", "yes", "y")


def is_not_applicable(row: Optional[Dict[str, Any]]) -> bool:
    """Return True if the portal marks this class N/A, not enrolled, suspended, or withdrawn."""
    if not row:
        return False
    if get_status_code(row) == "2":
        return True
    if _is_truthy_flag(row.get("notEnrolled")):
        return True
    return str(row.get("studentOtherStatus") or "").strip() in _OTHER_STATUS_NA


def is_on_leave(row: Optional[Dict[str, Any]]) -> bool:
    """Return True if the student is marked On Leave (studentOtherStatus == '3') and not signed in."""
    if not row or is_signed_in(row):
        return False
    return str(row.get("studentOtherStatus") or "").strip() == "3"


def is_attendance_closed(row: Optional[Dict[str, Any]]) -> bool:
    """Return True if the portal explicitly closed/ended the attendance session (studentCourseSign == '2' or isEnd)."""
    if not row:
        return False
    if str(row.get("studentCourseSign") or "").strip() == "2":
        return True
    return _is_truthy_flag(row.get("isEnd"))


def is_class_time_ended(
    row: Optional[Dict[str, Any]],
    *,
    now: Optional[_dt.datetime] = None,
    today_iso: Optional[str] = None,
    now_hhmm: Optional[str] = None,
) -> bool:
    """Return True if the class session itself has ended (portal backGroundColor == '2' or now > endClassTime)."""
    if not row:
        return False
    if str(row.get("backGroundColor") or "").strip() == "2":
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
    if end_m >= 0 and now_m >= 0 and now_m > end_m:
        return True
    return False


def is_class_ended(
    row: Optional[Dict[str, Any]],
    *,
    now: Optional[_dt.datetime] = None,
    today_iso: Optional[str] = None,
    now_hhmm: Optional[str] = None,
) -> bool:
    """Return True if attendance was closed by the portal or the class session has ended."""
    if not row:
        return False
    if is_attendance_closed(row):
        return True
    return is_class_time_ended(row, now=now, today_iso=today_iso, now_hhmm=now_hhmm)


def is_closed_or_ended_error(msg: str) -> bool:
    """Return True if a submit rejection message indicates attendance is closed, ended, not started, or locked."""
    low = str(msg or "").strip().lower()
    if not low:
        return False
    if any(k in low for k in _PIN_ERROR_TOKENS) and not any(k in low for k in _EXPLICIT_CLOSED_TOKENS):
        return False
    return any(k in low for k in _CLOSED_ERROR_TOKENS)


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
    if is_not_applicable(row) or is_on_leave(row):
        return False
    if _is_truthy_flag(row.get("teacherMarkedAbsentLocked")):
        return False
    if is_class_ended(row, now=now, today_iso=today_iso, now_hhmm=now_hhmm):
        return False
    # Official portal blocks sign-in ("Attendance has not started yet") when attendanceStatus is empty/null.
    if st == "" and (
        str(row.get("backGroundColor") or "").strip() != ""
        or str(row.get("studentCourseSign") or "").strip() != ""
        or str(row.get("attendanceStatusName") or "").strip() != ""
    ):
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
    val = _parse_hhmm_minutes(hhmm)
    return val if val is not None else -1


def is_class_active_now(cls: Dict[str, Any], now_hhmm: str) -> bool:
    now_m = _to_minutes(now_hhmm)
    start_m = _to_minutes(cls.get("startClassTime") or cls.get("startTime") or "")
    end_m = _to_minutes(cls.get("endClassTime") or cls.get("endTime") or "")
    if now_m < 0 or start_m < 0 or end_m < 0:
        return False
    return (start_m - 5) <= now_m <= (end_m + 5)


def classify_class_badge(
    cls: Dict[str, Any],
    day_offset: int = 0,
    *,
    today_iso: Optional[str] = None,
    now_hhmm: Optional[str] = None,
) -> tuple[str, str, bool]:
    """Return ``(badge_label, badge_tone, can_checkin)`` consistently across desktop UIs."""
    signed = is_signed_in(cls)
    open_now = (day_offset == 0) and is_open_for_student(cls, today_iso=today_iso, now_hhmm=now_hhmm)
    code_st = get_status_code(cls)
    closed_att = is_attendance_closed(cls)
    time_ended = is_class_time_ended(cls, today_iso=today_iso, now_hhmm=now_hhmm)
    has_recorded_slot = bool(cls.get("settingId")) and (
        code_st != "" or (
            str(cls.get("backGroundColor") or "").strip() == ""
            and str(cls.get("studentCourseSign") or "").strip() == ""
            and str(cls.get("attendanceStatusName") or "").strip() == ""
        )
    )

    if signed:
        return "Signed In", "success", False
    if open_now:
        return "Open", "warn", True
    if is_on_leave(cls):
        return "On Leave", "info", False
    if is_not_applicable(cls):
        return "N/A", "neutral", False
    if _is_truthy_flag(cls.get("teacherMarkedAbsentLocked")):
        return "Absent", "danger", False
    if day_offset > 0:
        return "Upcoming", "info", False
    if day_offset < 0:
        return ("Absent", "danger", False) if has_recorded_slot else ("Past", "neutral", False)
    if closed_att and not time_ended:
        return ("Closed", "danger", False) if has_recorded_slot else ("Closed", "neutral", False)
    if time_ended or closed_att:
        return ("Absent", "danger", False) if has_recorded_slot else ("Ended", "neutral", False)
    return "Not Open", "neutral", False


def summarize_today_status(
    classes: Optional[List[Dict[str, Any]]],
    *,
    now: Optional[_dt.datetime] = None,
    today_iso: Optional[str] = None,
    now_hhmm: Optional[str] = None,
) -> str:
    """Return a concise, accurate Today status headline derived from the live API fields."""
    rows = list(classes or [])
    cur_date, cur_hhmm, _, _ = get_kl_now(now)
    ref_date = str(today_iso or cur_date).strip()[:10]
    ref_hhmm = str(now_hhmm or cur_hhmm).strip()

    open_cls = select_open_classes(rows, today_iso=ref_date, now_hhmm=ref_hhmm)
    if open_cls:
        return f"{len(open_cls)} open"
    if not rows:
        return "No open attendance"

    relevant = [c for c in rows if not is_not_applicable(c) and not is_on_leave(c)]
    if relevant and all(is_signed_in(c) for c in relevant):
        return "All signed in"

    now_m = _to_minutes(ref_hhmm)

    def _is_ongoing_class(c: Dict[str, Any]) -> bool:
        if is_class_time_ended(c, today_iso=ref_date, now_hhmm=ref_hhmm):
            return False
        bg = str(c.get("backGroundColor") or "").strip()
        if bg == "1":
            return True
        if bg == "0":
            return False
        s_m = _to_minutes(c.get("startClassTime") or c.get("startTime") or "")
        e_m = _to_minutes(c.get("endClassTime") or c.get("endTime") or "")
        return now_m >= 0 and s_m >= 0 and e_m >= 0 and s_m <= now_m <= e_m

    # Ongoing class whose attendance was closed or locked absent
    for c in relevant:
        if is_signed_in(c):
            continue
        if (is_attendance_closed(c) or _is_truthy_flag(c.get("teacherMarkedAbsentLocked"))) and _is_ongoing_class(c):
            return "Attendance closed"

    # All classes for today have finished (or are already signed in / locked / closed)
    if relevant and all(
        is_signed_in(c)
        or is_class_ended(c, today_iso=ref_date, now_hhmm=ref_hhmm)
        or _is_truthy_flag(c.get("teacherMarkedAbsentLocked"))
        for c in relevant
    ):
        any_closed_missed = any(
            not is_signed_in(c)
            and (
                bool(c.get("settingId"))
                or is_attendance_closed(c)
                or _is_truthy_flag(c.get("teacherMarkedAbsentLocked"))
            )
            for c in relevant
        )
        return "Attendance ended" if any_closed_missed else "All classes ended"

    # Currently in a class where attendance hasn't been opened yet
    if any(not is_signed_in(c) and _is_ongoing_class(c) for c in relevant):
        return "Attendance not open yet"

    return "No open attendance"


def select_hud_target_room(
    classes: List[Dict[str, Any]],
    *,
    now_hhmm: Optional[str] = None,
) -> str:
    """Pick the best classroom name for the live AP HUD (open -> ongoing/upcoming -> any)."""
    for cls in select_open_classes(classes, now_hhmm=now_hhmm):
        if cls.get("roomName"):
            return str(cls["roomName"]).strip()
    ref_hhmm = now_hhmm if now_hhmm is not None else get_kl_now()[1]
    ref_m = _to_minutes(ref_hhmm)
    for cls in classes or []:
        end_t = str(cls.get("endClassTime") or cls.get("endTime") or "")
        end_m = _to_minutes(end_t)
        if end_m >= 0 and ref_m >= 0 and end_m >= ref_m and cls.get("roomName"):
            return str(cls["roomName"]).strip()
    for cls in classes or []:
        if cls.get("roomName"):
            return str(cls["roomName"]).strip()
    return ""


class _CookieResponseAdapter:
    """Minimal adapter allowing http.cookiejar.CookieJar.extract_cookies on http.client responses."""

    def __init__(self, msg: Any) -> None:
        self._msg = msg

    def info(self) -> Any:
        return self._msg


def _enable_tcp_nodelay(conn: Any) -> None:
    """Disable Nagle's algorithm so small HTTP headers + JSON bodies don't hit 40-200ms delayed-ACK stalls."""
    sock = getattr(conn, "sock", None)
    if sock is not None and hasattr(sock, "setsockopt"):
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass


class HttpTransport:
    """Thread-safe HTTP/1.1 keep-alive transport with persistent CookieJar, gzip, TCP_NODELAY, and TLS pre-warming."""

    def __init__(self, timeout: float = 15.0):
        self.timeout = timeout
        self.cookie_jar = http.cookiejar.CookieJar()
        self.ctx = build_ssl_context()
        self._pool_lock = threading.Lock()
        self._cookie_lock = threading.Lock()
        self._pool: Dict[Tuple[str, str, int], List[http.client.HTTPConnection]] = {}
        self._prewarm_events: Dict[Tuple[str, str, int], threading.Event] = {}
        self._closed = False

    def _new_connection(self, scheme: str, host: str, port: int) -> http.client.HTTPConnection:
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=self.timeout, context=self.ctx)
        return http.client.HTTPConnection(host, port, timeout=self.timeout)

    def prewarm(self, url: str) -> bool:
        """Eagerly open and TLS-handshake a pooled keep-alive connection to ``url``'s origin."""
        parsed = urllib.parse.urlsplit(url)
        scheme = (parsed.scheme or "https").lower()
        host = parsed.hostname or ""
        if not host:
            return False
        port = parsed.port or (443 if scheme == "https" else 80)
        key = (scheme, host, port)

        with self._pool_lock:
            if self._closed or self._pool.get(key) or key in self._prewarm_events:
                return False
            evt = threading.Event()
            self._prewarm_events[key] = evt

        conn = self._new_connection(scheme, host, port)
        try:
            conn.connect()
            _enable_tcp_nodelay(conn)
            with self._pool_lock:
                if self._closed:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    return False
                bucket = self._pool.setdefault(key, [])
                if len(bucket) < 4:
                    bucket.append(conn)
                    return True
            try:
                conn.close()
            except Exception:
                pass
            return False
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            return False
        finally:
            with self._pool_lock:
                if self._prewarm_events.get(key) is evt:
                    self._prewarm_events.pop(key, None)
            evt.set()

    def prewarm_async(self, url: str) -> threading.Thread:
        """Start ``prewarm(url)`` in a background daemon thread."""
        t = threading.Thread(target=self.prewarm, args=(url,), daemon=True)
        t.start()
        return t

    def _checkout(
        self,
        scheme: str,
        host: str,
        port: int,
        *,
        force_new: bool = False,
    ) -> Tuple[http.client.HTTPConnection, bool]:
        if not force_new:
            key = (scheme, host, port)
            prewarm_evt: Optional[threading.Event] = None
            with self._pool_lock:
                bucket = self._pool.get(key)
                if bucket:
                    return bucket.pop(), True
                prewarm_evt = self._prewarm_events.get(key)
            if prewarm_evt is not None:
                # Wait briefly if a parallel TLS pre-warm to this exact host is finishing now
                prewarm_evt.wait(timeout=0.18)
                with self._pool_lock:
                    bucket = self._pool.get(key)
                    if bucket:
                        return bucket.pop(), True
        return self._new_connection(scheme, host, port), False

    def _drain_bucket(self, scheme: str, host: str, port: int) -> None:
        key = (scheme, host, port)
        with self._pool_lock:
            stale = self._pool.pop(key, [])
        for conn in stale:
            try:
                conn.close()
            except Exception:
                pass

    def _checkin(self, scheme: str, host: str, port: int, conn: http.client.HTTPConnection) -> None:
        key = (scheme, host, port)
        with self._pool_lock:
            if not self._closed:
                bucket = self._pool.setdefault(key, [])
                if len(bucket) < 4:
                    bucket.append(conn)
                    return
        try:
            conn.close()
        except Exception:
            pass

    def close(self) -> None:
        with self._pool_lock:
            self._closed = True
            buckets = list(self._pool.values())
            self._pool.clear()
        for bucket in buckets:
            for conn in bucket:
                try:
                    conn.close()
                except Exception:
                    pass

    def request(
        self,
        url: str,
        method: str = "GET",
        headers: Optional[Dict[str, str]] = None,
        data: Optional[bytes] = None,
    ) -> tuple[int, Dict[str, str], bytes]:
        parsed = urllib.parse.urlsplit(url)
        scheme = (parsed.scheme or "https").lower()
        host = parsed.hostname or ""
        if not host:
            raise PortalError(f"Network error: invalid URL {url}")
        port = parsed.port or (443 if scheme == "https" else 80)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"

        req_headers = dict(headers or {})
        low_keys = {k.lower() for k in req_headers}
        if "connection" not in low_keys:
            req_headers["Connection"] = "keep-alive"
        if "accept-encoding" not in low_keys:
            req_headers["Accept-Encoding"] = "gzip"

        cookie_req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
        with self._cookie_lock:
            self.cookie_jar.add_cookie_header(cookie_req)
        send_headers = dict(cookie_req.header_items())
        if data is not None and "content-length" not in {k.lower() for k in send_headers}:
            send_headers["Content-Length"] = str(len(data))

        for attempt in range(2):
            conn, reused = self._checkout(scheme, host, port, force_new=(attempt > 0))
            try:
                if isinstance(conn, http.client.HTTPConnection) and conn.sock is None:
                    conn.connect()
                _enable_tcp_nodelay(conn)
                conn.request(method, target, body=data, headers=send_headers)
                resp = conn.getresponse()
                raw_body = resp.read()
                status = int(resp.status)
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                with self._cookie_lock:
                    self.cookie_jar.extract_cookies(_CookieResponseAdapter(resp.msg), cookie_req)
                if resp.will_close or resp_headers.get("connection", "").lower() == "close":
                    conn.close()
                else:
                    self._checkin(scheme, host, port, conn)
                if resp_headers.get("content-encoding", "").lower() == "gzip" and raw_body:
                    try:
                        raw_body = gzip.decompress(raw_body)
                    except Exception:
                        pass
                return status, resp_headers, raw_body
            except (http.client.HTTPException, ConnectionResetError, BrokenPipeError, OSError) as err:
                try:
                    conn.close()
                except Exception:
                    pass
                if reused and attempt == 0 and not isinstance(err, (TimeoutError, ssl.SSLCertVerificationError)):
                    self._drain_bucket(scheme, host, port)
                    continue
                raise PortalError(f"Network error: {err}") from err
        raise PortalError("Network error: request failed")

    def get_cookie(self, name: str) -> str:
        with self._cookie_lock:
            for cookie in self.cookie_jar:
                if cookie.name == name and cookie.value and cookie.value != "deleteMe":
                    return cookie.value
        return ""

    def export_cookies(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        with self._cookie_lock:
            for cookie in self.cookie_jar:
                if not cookie.name or not cookie.value or cookie.value == "deleteMe":
                    continue
                out.append(
                    {
                        "name": str(cookie.name),
                        "value": str(cookie.value),
                        "domain": str(cookie.domain or ""),
                        "domain_initial_dot": bool(cookie.domain_initial_dot),
                        "path": str(cookie.path or "/"),
                        "secure": bool(cookie.secure),
                        "expires": cookie.expires,
                    }
                )
        return out

    def import_cookies(self, items: List[Dict[str, Any]]) -> None:
        if not items:
            return
        with self._cookie_lock:
            for item in items:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                val = str(item.get("value") or "")
                domain = str(item.get("domain") or "acad.xmu.edu.my").strip()
                if not name or not val or val == "deleteMe" or not domain:
                    continue
                path = str(item.get("path") or "/")
                exp = item.get("expires")
                try:
                    exp_int = int(exp) if exp is not None else None
                except (TypeError, ValueError):
                    exp_int = None
                cookie = http.cookiejar.Cookie(
                    version=0,
                    name=name,
                    value=val,
                    port=None,
                    port_specified=False,
                    domain=domain,
                    domain_specified=True,
                    domain_initial_dot=bool(item.get("domain_initial_dot", domain.startswith("."))),
                    path=path,
                    path_specified=True,
                    secure=bool(item.get("secure", True)),
                    expires=exp_int,
                    discard=exp_int is None,
                    comment=None,
                    comment_url=None,
                    rest={},
                    rfc2109=False,
                )
                self.cookie_jar.set_cookie(cookie)


def serialize_portal_session(
    session: Optional[Dict[str, Any]],
    *,
    semester_id: str = "",
) -> Optional[Dict[str, Any]]:
    """Extract serializable token/cookies/headers from a live session dict for encrypted local persistence."""
    if not isinstance(session, dict):
        return None
    auth_token = str(session.get("auth_token") or "").strip()
    if not auth_token:
        return None
    tr = session.get("transport")
    cookies = tr.export_cookies() if (tr is not None and hasattr(tr, "export_cookies")) else []
    extra = session.get("extra_headers") if isinstance(session.get("extra_headers"), dict) else {}
    return {
        "auth_token": auth_token,
        "cookies": cookies,
        "extra_headers": {str(k): str(v) for k, v in extra.items() if k and v},
        "semester_id": str(semester_id or "").strip(),
    }


def restore_portal_session(
    cached: Optional[Dict[str, Any]],
    *,
    timeout: float = 15.0,
    prewarm: bool = False,
) -> Optional[Dict[str, Any]]:
    """Rebuild a live session dict (adopting an early pre-warmed HttpTransport if ready) from persisted cache."""
    if not isinstance(cached, dict) or not cached.get("session_valid", True):
        return None
    auth_token = str(cached.get("auth_token") or "").strip()
    if not auth_token:
        return None
    tr = take_early_prewarm_transport(timeout=timeout) or HttpTransport(timeout=timeout)
    raw_cookies = cached.get("cookies")
    if isinstance(raw_cookies, list):
        tr.import_cookies(raw_cookies)
    if prewarm:
        tr.prewarm_async(ACAD_BASE_URL)
    raw_extra = cached.get("extra_headers")
    extra_headers = {str(k): str(v) for k, v in (raw_extra or {}).items() if k and v} if isinstance(raw_extra, dict) else {}
    return {
        "transport": tr,
        "auth_token": auth_token,
        "extra_headers": extra_headers,
        "restored": True,
    }


_EARLY_PREWARM_LOCK = threading.Lock()
_EARLY_PREWARM_TRANSPORT: Optional[HttpTransport] = None


def prewarm_acad_early(*, timeout: float = 15.0) -> Optional[HttpTransport]:
    """Start an early process-wide TLS handshake to acad.xmu.edu.my at app entry before imports/UI settle."""
    global _EARLY_PREWARM_TRANSPORT
    with _EARLY_PREWARM_LOCK:
        if _EARLY_PREWARM_TRANSPORT is not None and not _EARLY_PREWARM_TRANSPORT._closed:
            return _EARLY_PREWARM_TRANSPORT
        tr = HttpTransport(timeout=timeout)
        _EARLY_PREWARM_TRANSPORT = tr
    tr.prewarm_async(ACAD_BASE_URL)
    return tr


def take_early_prewarm_transport(*, timeout: Optional[float] = None) -> Optional[HttpTransport]:
    """Claim the early pre-warmed HttpTransport once (returns None if already claimed or not started)."""
    global _EARLY_PREWARM_TRANSPORT
    with _EARLY_PREWARM_LOCK:
        tr = _EARLY_PREWARM_TRANSPORT
        _EARLY_PREWARM_TRANSPORT = None
    if tr is None or tr._closed:
        return None
    if timeout is not None:
        tr.timeout = timeout
    return tr


def close_session(session: Optional[Dict[str, Any]]) -> None:
    """Best-effort close of a session's pooled HTTP transport."""
    if not isinstance(session, dict):
        return
    transport = session.get("transport")
    if transport is not None and hasattr(transport, "close"):
        try:
            transport.close()
        except Exception:
            pass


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

    created_transport = transport is None
    tr = transport or take_early_prewarm_transport() or HttpTransport()
    u = str(username).strip().upper()
    enc_pass = encrypt_cas_password(password)

    # Pre-warm acad.xmu.edu.my DNS+TCP+TLS in parallel while CAS validates credentials (~80-200ms saved)
    if isinstance(tr, HttpTransport):
        tr.prewarm_async(ACAD_BASE_URL)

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

    try:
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
        if not isinstance(ticket_json, dict):
            raise PortalError(f"Invalid CAS response payload (HTTP {status})")

        data_obj = ticket_json.get("data") if isinstance(ticket_json.get("data"), dict) else {}
        meta_obj = ticket_json.get("meta") if isinstance(ticket_json.get("meta"), dict) else {}
        raw_err_code = data_obj.get("code") or ticket_json.get("code") or meta_obj.get("code") or ""
        err_code = str(raw_err_code).strip().upper()
        if err_code in _CAS_AUTH_MESSAGES:
            raise AuthError(_CAS_AUTH_MESSAGES[err_code], cas_code=err_code)

        if status >= 400:
            raise PortalError(f"CAS login failed (HTTP {status})")

        ticket = ticket_json.get("ticket") or data_obj.get("ticket")
        if not ticket:
            msg = meta_obj.get("message") or err_code or "CAS did not return a service ticket"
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
        if not isinstance(info_json, dict):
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
    except Exception:
        if created_transport and hasattr(tr, "close"):
            try:
                tr.close()
            except Exception:
                pass
        raise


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
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise PortalError(f"Invalid JSON from {api_path}") from exc
    if not isinstance(parsed, dict):
        raise PortalError(f"Invalid JSON object from {api_path}")
    return parsed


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


def _normalize_class_record(raw: Dict[str, Any], default_date: str = "") -> Dict[str, Any]:
    return {
        "arrangeDate": str(raw.get("arrangeDate") or default_date).strip()[:10],
        "week": str(raw.get("week") or "").strip(),
        "courseId": str(raw.get("courseId") or "").strip(),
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
        "backGroundColor": str(raw.get("backGroundColor") or "").strip(),
        "studentOtherStatus": str(raw.get("studentOtherStatus") or "").strip(),
        "notEnrolled": _is_truthy_flag(raw.get("notEnrolled")),
        "attendanceMethod": str(raw.get("attendanceMethod") or "").strip(),
        "attendanceStatusName": str(raw.get("attendanceStatusName") or "").strip(),
        "isEnd": _is_truthy_flag(raw.get("isEnd")),
        "teacherMarkedAbsentLocked": _is_truthy_flag(raw.get("teacherMarkedAbsentLocked")),
    }


def _extract_portal_records(
    res: Dict[str, Any],
    endpoint: str,
    *,
    allow_list_data: bool = False,
) -> List[Any]:
    """Validate Academic Portal meta/statusCode/data envelope and return the records list."""
    meta = res.get("meta") if isinstance(res.get("meta"), dict) else {}
    if meta.get("success") is False:
        raise PortalError(str(meta.get("message") or f"{endpoint} returned success=false"))
    status_code = meta.get("statusCode")
    if status_code not in (None, "", 200, "200"):
        raise PortalError(str(meta.get("message") or f"{endpoint} statusCode {status_code}"))
    data = res.get("data")
    if allow_list_data:
        if not isinstance(data, (dict, list)):
            raise PortalError(f"{endpoint} returned invalid data payload")
        records = (data.get("records") or data.get("list") or []) if isinstance(data, dict) else data
    else:
        if not isinstance(data, dict):
            raise PortalError(f"Academic API returned invalid data payload on {endpoint}")
        records = data.get("records") or data.get("list") or data.get("rows") or []
    if not isinstance(records, list):
        raise PortalError(f"Academic API returned non-list records on {endpoint}")
    return records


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
    records = _extract_portal_records(res, "attendance query/opt")
    normalized = [_normalize_class_record(raw, default_date=target_date) for raw in records]
    normalized.sort(key=lambda r: r["startClassTime"])
    return normalized


def fetch_semester_classes(
    session: Dict[str, Any],
    semester_id: Optional[str] = None,
    now: Optional[_dt.datetime] = None,
) -> List[Dict[str, Any]]:
    """Fetch all scheduled class sessions for the full semester via query/opt (no arrangeDate filter)."""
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
                "semesterId": sem,
            },
        },
    )
    records = _extract_portal_records(res, "semester query/opt")
    normalized = [_normalize_class_record(raw) for raw in records]
    normalized.sort(key=lambda r: (r["arrangeDate"], r["startClassTime"]))
    return normalized


def fetch_course_attendance_records(
    session: Dict[str, Any],
    semester_id: Optional[str] = None,
    now: Optional[_dt.datetime] = None,
) -> List[Dict[str, Any]]:
    """Fetch official per-course attendance stats (hours & rate %) from queryStudentCourse."""
    sem = semester_id or fetch_current_semester(session, now=now)
    res = acad_request(
        session,
        "/mobile/api/jwxt-ktkq/mobile/attendance/queryStudentCourse",
        method="POST",
        body={"pageNo": 1, "pageSize": 500, "param": {"termId": sem}},
    )
    records = _extract_portal_records(res, "queryStudentCourse", allow_list_data=True)
    out: List[Dict[str, Any]] = []
    for raw in records:
        if not isinstance(raw, dict):
            continue
        term = str(raw.get("termId") or raw.get("semesterId") or "").strip()
        if sem and term and term != sem:
            continue
        out.append(raw)
    return out


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return default


def _session_duration_hours(cls: Dict[str, Any]) -> float:
    s = _to_minutes(cls.get("startClassTime") or cls.get("startTime") or "")
    e = _to_minutes(cls.get("endClassTime") or cls.get("endTime") or "")
    if s >= 0 and e > s:
        return round((e - s) / 60.0, 2)
    return 2.0


def _fmt_hours(val: float) -> str:
    rounded = round(float(val), 1)
    if abs(rounded - round(rounded)) < 0.05:
        return f"{int(round(rounded))}h"
    return f"{rounded:.1f}h"


def _pick_skippable_sessions(durations: List[float], budget_hours: float, *, reverse: bool) -> List[float]:
    if not durations or budget_hours <= 1e-6:
        return []
    ordered = sorted(durations, reverse=reverse)
    used = 0.0
    picked: List[float] = []
    for d in ordered:
        if d <= 0:
            continue
        if used + d <= budget_hours + 1e-6:
            used += d
            picked.append(float(d))
        else:
            break
    return picked


def _count_skippable_sessions(durations: List[float], budget_hours: float, *, reverse: bool) -> int:
    return len(_pick_skippable_sessions(durations, budget_hours, reverse=reverse))


def _format_duration_combo(picked: List[float]) -> str:
    if not picked:
        return ""
    grouped: Dict[str, int] = {}
    for d in picked:
        key = _fmt_hours(d)
        grouped[key] = grouped.get(key, 0) + 1
    return "+".join(f"{cnt}×{lbl}" for lbl, cnt in grouped.items())


def _format_skip_breakdown(
    rem_durs: List[float],
    safe_skip_h: float,
    safe_min: int,
    safe_max: int,
) -> str:
    if safe_max <= 0 or safe_min == safe_max:
        return ""
    short_combo = _format_duration_combo(_pick_skippable_sessions(rem_durs, safe_skip_h, reverse=False))
    if not short_combo:
        return ""
    if safe_min == 0:
        return f"{short_combo} only"
    long_combo = _format_duration_combo(_pick_skippable_sessions(rem_durs, safe_skip_h, reverse=True))
    if not long_combo or long_combo == short_combo:
        return short_combo
    return f"{long_combo} or {short_combo}"


def _format_short_date(date_iso: str) -> str:
    try:
        d = _dt.date.fromisoformat(str(date_iso)[:10])
    except Exception:
        return str(date_iso or "")
    return f"{d.strftime('%a, %b')} {d.day}"


def build_course_sessions(
    semester_classes: Optional[List[Dict[str, Any]]],
    *,
    course_id: str = "",
    course_code: str = "",
    today_iso: Optional[str] = None,
    now_hhmm: Optional[str] = None,
    now: Optional[_dt.datetime] = None,
) -> List[Dict[str, Any]]:
    """Build chronological per-session history and upcoming schedule for a single course."""
    cur_date, cur_hhmm, _, _ = get_kl_now(now)
    ref_date = str(today_iso or cur_date).strip()[:10]
    ref_hhmm = str(now_hhmm or cur_hhmm).strip()
    try:
        ref_dt = _dt.date.fromisoformat(ref_date)
    except Exception:
        ref_dt = None

    cid_target = str(course_id or "").strip()
    code_target = str(course_code or "").strip()
    if not cid_target and not code_target:
        return []

    matched: List[Dict[str, Any]] = []
    for cls in semester_classes or []:
        if not isinstance(cls, dict):
            continue
        cid = str(cls.get("courseId") or "").strip()
        code = str(cls.get("courseCode") or "").strip()
        if cid_target and cid:
            if cid != cid_target:
                continue
        elif code_target:
            if code != code_target:
                continue
        else:
            continue

        arr_date = str(cls.get("arrangeDate") or "").strip()[:10]
        day_offset = 0
        if ref_dt is not None and len(arr_date) == 10:
            try:
                day_offset = (_dt.date.fromisoformat(arr_date) - ref_dt).days
            except Exception:
                day_offset = 0
        badge, tone, can_checkin = classify_class_badge(
            cls,
            day_offset,
            today_iso=ref_date,
            now_hhmm=ref_hhmm,
        )
        st = get_status_code(cls)
        ended = is_class_ended(cls, today_iso=ref_date, now_hhmm=ref_hhmm)
        upcoming = bool(
            st not in ("0", "1", "2")
            and not is_not_applicable(cls)
            and not is_on_leave(cls)
            and str(cls.get("studentCourseSign") or "").strip() != "2"
            and not ended
            and (not arr_date or arr_date >= ref_date)
        )
        start_t = str(cls.get("startClassTime") or cls.get("startTime") or "").strip()[:5]
        end_t = str(cls.get("endClassTime") or cls.get("endTime") or "").strip()[:5]
        dur = _session_duration_hours(cls)
        matched.append(
            {
                "dateIso": arr_date,
                "dateLabel": _format_short_date(arr_date),
                "startClassTime": start_t,
                "endClassTime": end_t,
                "timeRange": f"{start_t} – {end_t}" if (start_t and end_t) else "",
                "roomName": str(cls.get("roomName") or "Campus").strip() or "Campus",
                "hours": dur,
                "hoursLabel": _fmt_hours(dur),
                "badge": badge,
                "badgeTone": tone,
                "canCheckin": can_checkin,
                "upcoming": upcoming,
                "settingId": str(cls.get("settingId") or ""),
            }
        )

    matched.sort(key=lambda s: (s["dateIso"], s["startClassTime"]))
    return matched


def simulate_course_attendance(
    course: Dict[str, Any],
    extra_skip_hours: float,
    *,
    threshold: float = 0.80,
) -> Dict[str, Any]:
    """Compute projected final attendance rate and remaining buffer after simulating extra skipped hours."""
    conducted_h = max(0.0, _safe_float(course.get("conductedHours"), 0.0))
    absent_h = max(0.0, _safe_float(course.get("absentHours"), 0.0))
    rem_h = max(0.0, _safe_float(course.get("remainingHours"), 0.0))
    total_h = _safe_float(course.get("projectedTotalHours"), 0.0)
    if total_h <= 0.0:
        total_h = round(conducted_h + rem_h, 2)
    extra_h = max(0.0, min(rem_h, float(extra_skip_hours or 0.0)))
    sim_absent_h = round(absent_h + extra_h, 2)
    thresh_pct = float(threshold) * 100.0
    max_absent_h = total_h * (1.0 - float(threshold))
    buffer_h = round(max_absent_h - sim_absent_h, 2) if total_h > 0.0 else 0.0
    if total_h > 0.0:
        sim_rate = round(100.0 * max(0.0, total_h - sim_absent_h) / total_h, 1)
    else:
        sim_rate = None
    meets = (sim_rate is None) or (sim_rate + 1e-6 >= thresh_pct)
    if sim_rate is None:
        tone = "neutral"
    elif not meets:
        tone = "danger"
    elif sim_rate < thresh_pct + 5.0:
        tone = "warn"
    else:
        tone = "success"
    return {
        "extraSkipHours": round(extra_h, 2),
        "simulatedAbsentHours": sim_absent_h,
        "projectedTotalHours": round(total_h, 2),
        "simulatedRatePercent": sim_rate,
        "remainingBufferHours": buffer_h,
        "meetsThreshold": meets,
        "tone": tone,
    }


def build_week_schedule(
    schedule_by_date: Dict[str, List[Dict[str, Any]]],
    *,
    week_offset: int = 0,
    today_iso: Optional[str] = None,
    now_hhmm: Optional[str] = None,
    now: Optional[_dt.datetime] = None,
    calendar: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a Mon–Sun weekly timetable snapshot from date->classes map (zero network calls)."""
    cur_date, cur_hhmm, _, _ = get_kl_now(now)
    ref_date_str = str(today_iso or cur_date).strip()[:10]
    ref_hhmm = str(now_hhmm or cur_hhmm).strip()
    ref_date = _dt.date.fromisoformat(ref_date_str)
    w_off = max(-8, min(8, int(week_offset)))
    monday = ref_date - _dt.timedelta(days=ref_date.weekday()) + _dt.timedelta(weeks=w_off)
    sunday = monday + _dt.timedelta(days=6)

    day_names = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    days_out: List[Dict[str, Any]] = []
    week_label = ""
    total_classes = 0
    has_weekend = False

    for idx in range(7):
        d = monday + _dt.timedelta(days=idx)
        d_iso = d.isoformat()
        day_offset = (d - ref_date).days
        raw_rows = list((schedule_by_date or {}).get(d_iso) or [])
        raw_rows.sort(key=lambda r: str(r.get("startClassTime") or r.get("startTime") or ""))
        cal_info = get_date_calendar_info(d_iso, calendar=calendar, classes=raw_rows)
        if not week_label and cal_info.get("weekLabel"):
            week_label = str(cal_info["weekLabel"])

        ser_classes: List[Dict[str, Any]] = []
        for cls in raw_rows:
            badge, tone, open_now = classify_class_badge(
                cls,
                day_offset,
                today_iso=ref_date_str,
                now_hhmm=ref_hhmm,
            )
            start_t = str(cls.get("startClassTime") or cls.get("startTime") or "--:--").strip()[:5]
            end_t = str(cls.get("endClassTime") or cls.get("endTime") or "--:--").strip()[:5]
            code = str(cls.get("courseCode") or "").strip()
            name = str(cls.get("courseName") or "").strip()
            title = " ".join(p for p in (code, name) if p) or "Class"
            room = str(cls.get("roomName") or "Campus").strip() or "Campus"
            ser_classes.append(
                {
                    "courseCode": code or title,
                    "courseName": name,
                    "title": title,
                    "roomName": room,
                    "startClassTime": start_t,
                    "endClassTime": end_t,
                    "timeRange": f"{start_t} – {end_t}",
                    "settingId": str(cls.get("settingId") or ""),
                    "canCheckin": open_now,
                    "badge": badge,
                    "badgeTone": tone,
                }
            )
        total_classes += len(ser_classes)
        if idx >= 5 and ser_classes:
            has_weekend = True
        days_out.append(
            {
                "dateIso": d_iso,
                "shortDay": day_names[idx],
                "dayNum": str(d.day),
                "monthShort": d.strftime("%b"),
                "isToday": d_iso == ref_date_str,
                "dayOffset": day_offset,
                "holiday": str(cal_info.get("holiday") or ""),
                "classes": ser_classes,
            }
        )

    display_end = sunday if has_weekend else (monday + _dt.timedelta(days=4))
    if monday.month == display_end.month:
        range_label = f"{monday.strftime('%b')} {monday.day} – {display_end.day}"
    else:
        range_label = f"{monday.strftime('%b')} {monday.day} – {display_end.strftime('%b')} {display_end.day}"
    if monday.year != ref_date.year or display_end.year != ref_date.year:
        range_label = f"{range_label}, {display_end.year}"

    return {
        "weekOffset": w_off,
        "weekLabel": week_label,
        "rangeLabel": range_label,
        "isCurrentWeek": w_off == 0,
        "hasWeekendClasses": has_weekend,
        "totalClasses": total_classes,
        "days": days_out,
    }


def compute_attendance_summary(
    course_records: Optional[List[Dict[str, Any]]],
    semester_classes: Optional[List[Dict[str, Any]]],
    *,
    semester_id: str = "",
    today_iso: Optional[str] = None,
    now_hhmm: Optional[str] = None,
    now: Optional[_dt.datetime] = None,
    threshold: float = 0.80,
) -> Dict[str, Any]:
    """Compute per-course official attendance % and safe skips left against XMUM's 80% rule."""
    cur_date, cur_hhmm, _, _ = get_kl_now(now)
    ref_date = str(today_iso or cur_date).strip()[:10]
    ref_hhmm = str(now_hhmm or cur_hhmm).strip()

    # Group remaining upcoming session durations & fallback past stats from full-semester schedule
    rem_by_id: Dict[str, List[float]] = {}
    rem_by_code: Dict[str, List[float]] = {}
    fallback_courses: Dict[str, Dict[str, Any]] = {}

    for cls in semester_classes or []:
        cid = str(cls.get("courseId") or "").strip()
        code = str(cls.get("courseCode") or "").strip()
        name = str(cls.get("courseName") or "").strip()
        dur = _session_duration_hours(cls)
        st = get_status_code(cls)
        ended = is_class_ended(cls, today_iso=ref_date, now_hhmm=ref_hhmm)
        arr_date = str(cls.get("arrangeDate") or "").strip()[:10]
        is_future_or_active = (
            st not in ("0", "1", "2")
            and not is_not_applicable(cls)
            and not is_on_leave(cls)
            and str(cls.get("studentCourseSign") or "").strip() != "2"
            and not ended
            and (not arr_date or arr_date >= ref_date)
        )
        if is_future_or_active:
            if cid:
                rem_by_id.setdefault(cid, []).append(dur)
            if code:
                rem_by_code.setdefault(code, []).append(dur)

        key = code or cid
        if key:
            fb = fallback_courses.setdefault(
                key,
                {
                    "courseId": cid,
                    "courseCode": code,
                    "courseName": name,
                    "attendedCount": 0,
                    "absentCount": 0,
                    "attendedLearningTime": 0.0,
                    "absenceHours": 0.0,
                    "actualLearningTime": 0.0,
                    "leaveLearningTime": 0.0,
                    "attendanceRatePercent": None,
                    "noPhysicalClass": False,
                },
            )
            if name and not fb["courseName"]:
                fb["courseName"] = name
            if st == "1":
                fb["attendedCount"] += 1
                fb["attendedLearningTime"] += dur
                fb["actualLearningTime"] += dur
            elif st == "0" and cls.get("settingId") and ended:
                fb["absentCount"] += 1
                fb["absenceHours"] += dur
                fb["actualLearningTime"] += dur

    source_rows = list(course_records or [])
    if not source_rows:
        source_rows = list(fallback_courses.values())

    courses_out: List[Dict[str, Any]] = []
    for raw in source_rows:
        cid = str(raw.get("courseId") or "").strip()
        code = str(raw.get("courseCode") or "").strip()
        name = str(raw.get("courseName") or raw.get("courseEnglishName") or "").strip()
        if not code and not name:
            continue

        no_phys = bool(raw.get("noPhysicalClass"))
        attended_cnt = _safe_int(raw.get("attendedCount"), 0)
        absent_cnt = _safe_int(raw.get("absentCount"), 0)
        attended_h = _safe_float(raw.get("attendedLearningTime"), 0.0)
        absent_h = _safe_float(raw.get("absenceHours"), 0.0)
        leave_h = _safe_float(raw.get("leaveLearningTime"), 0.0)
        conducted_h = _safe_float(raw.get("actualLearningTime"), 0.0)
        if conducted_h <= 0 and (attended_h > 0 or absent_h > 0):
            conducted_h = attended_h + absent_h + leave_h

        rem_durs = list(rem_by_id.get(cid) or rem_by_code.get(code) or [])
        rem_count = len(rem_durs)
        rem_h = round(sum(rem_durs), 2)
        projected_total_h = round(conducted_h + rem_h, 2)

        raw_pct = raw.get("attendanceRatePercent")
        rate_pct: Optional[int]
        if raw_pct is not None and raw_pct != "":
            rate_pct = _safe_int(raw_pct, 0)
        elif conducted_h > 0:
            rate_pct = int(round(100.0 * max(0.0, conducted_h - absent_h) / conducted_h))
        else:
            rate_pct = None

        max_absent_h = projected_total_h * (1.0 - float(threshold))
        safe_skip_h = round(min(rem_h, max(0.0, max_absent_h - absent_h)), 2) if projected_total_h > 0 else 0.0
        safe_min = _count_skippable_sessions(rem_durs, safe_skip_h, reverse=True)
        safe_max = _count_skippable_sessions(rem_durs, safe_skip_h, reverse=False)
        best_final_pct = (
            round(100.0 * max(0.0, projected_total_h - absent_h) / projected_total_h, 1)
            if projected_total_h > 0
            else 100.0
        )

        if no_phys or (conducted_h <= 0 and rem_count == 0):
            skip_label, skip_tone, rate_tone = "N/A", "neutral", "neutral"
        elif best_final_pct + 1e-6 < threshold * 100.0:
            skip_label, skip_tone, rate_tone = "Below 80%", "danger", "danger"
        elif rem_count == 0:
            ok_final = (rate_pct is None) or (rate_pct >= int(round(threshold * 100)))
            skip_label = "Final" if ok_final else "Below 80%"
            skip_tone = "success" if ok_final else "danger"
            rate_tone = "success" if ok_final else "danger"
        elif safe_max == 0:
            skip_label, skip_tone = "0 skips left", "danger"
            rate_tone = "danger" if (rate_pct is not None and rate_pct < 80) else "warn"
        elif safe_min == 0:
            # Can only skip a shorter upcoming session (e.g. 1h), not a longer 2h session
            skip_label = f"{_fmt_hours(safe_skip_h)} left"
            skip_tone = "warn"
            rate_tone = "warn" if (rate_pct is not None and rate_pct < 85) else "success"
        elif safe_min == 1:
            skip_label = "1 skip left" if safe_max == 1 else f"1–{safe_max} skips"
            skip_tone = "warn"
            rate_tone = "warn" if (rate_pct is not None and rate_pct < 85) else "success"
        else:
            skip_label = f"{safe_min} skips left" if safe_min == safe_max else f"{safe_min}–{safe_max} skips"
            skip_tone = "success"
            rate_tone = "success" if (rate_pct is None or rate_pct >= 85) else "warn"

        skip_breakdown = _format_skip_breakdown(rem_durs, safe_skip_h, safe_min, safe_max) if rem_count > 0 else ""

        meta_parts: List[str] = []
        if conducted_h > 0:
            meta_parts.append(f"{_fmt_hours(attended_h)}/{_fmt_hours(conducted_h)}")
        if absent_cnt > 0:
            meta_parts.append(f"{absent_cnt} absent")
        elif conducted_h > 0:
            meta_parts.append("0 absent")
        if rem_count > 0:
            meta_parts.append(f"{rem_count} left")
        if rem_count > 0 and safe_skip_h > 0:
            buf_lbl = f"{_fmt_hours(safe_skip_h)} buffer"
            if skip_breakdown:
                buf_lbl += f" ({skip_breakdown})"
            meta_parts.append(buf_lbl)

        title = " ".join(p for p in (code, name) if p) or "Course"
        course_sessions = (
            build_course_sessions(
                semester_classes,
                course_id=cid,
                course_code=code,
                today_iso=ref_date,
                now_hhmm=ref_hhmm,
            )
            if semester_classes
            else []
        )
        courses_out.append(
            {
                "courseId": cid,
                "courseCode": code,
                "courseName": name,
                "title": title,
                "ratePercent": rate_pct,
                "rateLabel": f"{rate_pct}%" if rate_pct is not None else "N/A",
                "rateTone": rate_tone,
                "attendedCount": attended_cnt,
                "absentCount": absent_cnt,
                "attendedHours": round(attended_h, 2),
                "absentHours": round(absent_h, 2),
                "conductedHours": round(conducted_h, 2),
                "remainingCount": rem_count,
                "remainingHours": rem_h,
                "projectedTotalHours": projected_total_h,
                "safeSkipHours": safe_skip_h,
                "safeSkipMin": safe_min,
                "safeSkipMax": safe_max,
                "skipBreakdown": skip_breakdown,
                "skipLabel": skip_label,
                "skipTone": skip_tone,
                "bestFinalPercent": best_final_pct,
                "meta": " · ".join(meta_parts) or "No records yet",
                "noPhysicalClass": no_phys,
                "sessions": course_sessions,
            }
        )

    # Sort riskiest courses first; N/A / non-physical courses at bottom
    courses_out.sort(
        key=lambda c: (
            1 if (c["noPhysicalClass"] or c["ratePercent"] is None) else 0,
            c["safeSkipMin"],
            c["safeSkipHours"],
            c["ratePercent"] if c["ratePercent"] is not None else 999,
            c["courseCode"],
        )
    )

    rated = [c["ratePercent"] for c in courses_out if c["ratePercent"] is not None and not c["noPhysicalClass"]]
    overall_rate = int(round(sum(rated) / len(rated))) if rated else None
    at_risk_count = sum(1 for c in courses_out if c["skipTone"] in ("danger", "warn"))

    return {
        "semesterId": semester_id,
        "thresholdPercent": int(round(threshold * 100)),
        "overallRatePercent": overall_rate,
        "atRiskCount": at_risk_count,
        "courses": courses_out,
    }


# Official Malaysia & Selangor public holidays (2025-2027); XMUM portal calendar names override if present.
_MY_SELANGOR_HOLIDAYS: Dict[str, str] = {
    # 2025
    "2025-01-01": "New Year's Day",
    "2025-01-29": "Chinese New Year",
    "2025-01-30": "Chinese New Year",
    "2025-02-11": "Thaipusam",
    "2025-03-18": "Nuzul Al-Quran",
    "2025-03-31": "Hari Raya Aidilfitri",
    "2025-04-01": "Hari Raya Aidilfitri",
    "2025-05-01": "Labour Day",
    "2025-05-12": "Wesak Day",
    "2025-06-02": "Agong's Birthday",
    "2025-06-07": "Hari Raya Haji",
    "2025-06-27": "Awal Muharram",
    "2025-08-31": "National Day",
    "2025-09-01": "National Day (Observed)",
    "2025-09-05": "Maulidur Rasul",
    "2025-09-16": "Malaysia Day",
    "2025-10-20": "Deepavali",
    "2025-12-11": "Sultan of Selangor's Birthday",
    "2025-12-25": "Christmas Day",
    # 2026
    "2026-01-01": "New Year's Day",
    "2026-02-01": "Thaipusam",
    "2026-02-02": "Thaipusam (Observed)",
    "2026-02-17": "Chinese New Year",
    "2026-02-18": "Chinese New Year",
    "2026-03-07": "Nuzul Al-Quran",
    "2026-03-20": "Hari Raya Aidilfitri",
    "2026-03-21": "Hari Raya Aidilfitri",
    "2026-05-01": "Labour Day",
    "2026-05-27": "Hari Raya Haji",
    "2026-05-31": "Wesak Day",
    "2026-06-01": "Agong's Birthday",
    "2026-06-17": "Awal Muharram",
    "2026-08-25": "Maulidur Rasul",
    "2026-08-31": "National Day",
    "2026-09-16": "Malaysia Day",
    "2026-11-08": "Deepavali",
    "2026-11-09": "Deepavali (Observed)",
    "2026-12-11": "Sultan of Selangor's Birthday",
    "2026-12-25": "Christmas Day",
    # 2027
    "2027-01-01": "New Year's Day",
    "2027-01-22": "Thaipusam",
    "2027-02-06": "Chinese New Year",
    "2027-02-07": "Chinese New Year",
    "2027-02-08": "Chinese New Year (Observed)",
    "2027-02-24": "Nuzul Al-Quran",
    "2027-03-10": "Hari Raya Aidilfitri",
    "2027-03-11": "Hari Raya Aidilfitri",
    "2027-05-01": "Labour Day",
    "2027-05-17": "Hari Raya Haji",
    "2027-05-20": "Wesak Day",
    "2027-06-07": "Agong's Birthday",
    "2027-06-06": "Awal Muharram",
    "2027-08-15": "Maulidur Rasul",
    "2027-08-31": "National Day",
    "2027-09-16": "Malaysia Day",
    "2027-10-28": "Deepavali",
    "2027-12-11": "Sultan of Selangor's Birthday",
    "2027-12-25": "Christmas Day",
}

_CAL_DAY_COLS = (
    ("sunday", "sunFestivalName", "sunRemark"),
    ("monday", "monFestivalName", "monRemark"),
    ("tuesday", "tuesFestivalName", "tuesRemark"),
    ("wednesday", "wednesFestivalName", "wednesRemark"),
    ("thursday", "thursFestivalName", "thursRemark"),
    ("friday", "friFestivalName", "friRemark"),
    ("saturday", "saturFestivalName", "saturRemark"),
)


def parse_academic_calendar(
    records: Optional[List[Dict[str, Any]]],
    *,
    semester_id: str = "",
    today_iso: Optional[str] = None,
    now: Optional[_dt.datetime] = None,
) -> Dict[str, Any]:
    """Parse XMUM calendar/query rows into date->week and date->holiday maps (with MY/Selangor fallback)."""
    ref_today = str(today_iso or get_kl_now(now)[0]).strip()[:10]
    weeks_by_date: Dict[str, int] = {}
    holidays_by_date: Dict[str, str] = dict(_MY_SELANGOR_HOLIDAYS)
    current_week: Optional[int] = None
    max_week = 0

    for row in records or []:
        if not isinstance(row, dict):
            continue
        ym = str(row.get("yearMonth") or "").strip()[:7]
        wk_raw = row.get("week")
        wk: Optional[int] = None
        if wk_raw not in (None, ""):
            try:
                wk = int(wk_raw)
                if wk > max_week:
                    max_week = wk
            except (TypeError, ValueError):
                wk = None
        if wk is not None and str(row.get("isCurrentWeek") or "").strip() == "1":
            current_week = wk
        if len(ym) != 7 or ym[4] != "-":
            continue
        for day_col, fest_col, rem_col in _CAL_DAY_COLS:
            day_val = str(row.get(day_col) or "").strip()
            if not day_val.isdigit():
                continue
            date_iso = f"{ym}-{int(day_val):02d}"
            if wk is not None:
                weeks_by_date[date_iso] = wk
            fest = str(row.get(fest_col) or "").strip()
            rem = str(row.get(rem_col) or "").strip()
            label = fest or rem
            if label:
                holidays_by_date[date_iso] = label

    if current_week is None and ref_today in weeks_by_date:
        current_week = weeks_by_date[ref_today]

    return {
        "semesterId": semester_id,
        "totalWeeks": max_week,
        "currentWeek": current_week,
        "weeksByDate": weeks_by_date,
        "holidaysByDate": holidays_by_date,
    }


def fetch_academic_calendar(
    session: Dict[str, Any],
    semester_id: Optional[str] = None,
    now: Optional[_dt.datetime] = None,
) -> Dict[str, Any]:
    """Fetch XMUM academic calendar (week numbers & portal festivals) for the semester."""
    sem = semester_id or fetch_current_semester(session, now=now)
    q = urllib.parse.quote(sem, safe="")
    try:
        res = acad_request(
            session,
            f"/mobile/api/jwxt-jcsj/calendar/query?yearSemesterId={q}&pageNo=1&pageSize=100",
            method="GET",
        )
        data = res.get("data")
        records = (data.get("records") or data.get("list") or []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    except Exception:
        records = []
    return parse_academic_calendar(records, semester_id=sem, now=now)


def get_date_calendar_info(
    date_iso: str,
    calendar: Optional[Dict[str, Any]] = None,
    classes: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Return compact {week, weekLabel, holiday} metadata for a given YYYY-MM-DD date."""
    clean_date = str(date_iso or "").strip()[:10]
    cal = calendar or {}
    wk = (cal.get("weeksByDate") or {}).get(clean_date)
    if wk is None and classes:
        for c in classes:
            raw_wk = str(c.get("week") or "").strip()
            if raw_wk.isdigit():
                wk = int(raw_wk)
                break
    holidays = cal.get("holidaysByDate") or _MY_SELANGOR_HOLIDAYS
    holiday = str(holidays.get(clean_date) or "").strip()
    return {
        "week": wk,
        "weekLabel": f"W{wk}" if wk is not None else "",
        "holiday": holiday,
    }


def fetch_attendance_summary(
    username: str,
    password: str,
    *,
    session: Optional[Dict[str, Any]] = None,
    semester_id: Optional[str] = None,
    login_fn: Optional[Callable[[str, str], Dict[str, Any]]] = None,
    now: Optional[_dt.datetime] = None,
) -> Dict[str, Any]:
    """Authenticate (reusing session when valid) and return official per-course attendance % & safe skips."""
    auth_fn = login_fn or login_cas_http
    sess = session
    sem = semester_id

    if sess is None:
        sess = auth_fn(username, password)
        sem = sem or fetch_current_semester(sess, now=now)

    def _pull(active_sess: Dict[str, Any], active_sem: str) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        def _load_records() -> List[Dict[str, Any]]:
            try:
                return fetch_course_attendance_records(active_sess, semester_id=active_sem, now=now)
            except PortalError as exc:
                err_l = str(exc).lower()
                if any(tok in err_l for tok in ("expired", "401", "403", "unauth", "未登录", "登录", "invalid data")):
                    raise
                return []

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_recs = pool.submit(_load_records)
            fut_sem = pool.submit(fetch_semester_classes, active_sess, semester_id=active_sem, now=now)
            course_recs = fut_recs.result()
            sem_classes = fut_sem.result()
        return course_recs, sem_classes

    try:
        if not sem:
            sem = fetch_current_semester(sess, now=now)
        course_recs, sem_classes = _pull(sess, sem)
    except PortalError:
        if session is None:
            raise
        close_session(sess)
        sess = auth_fn(username, password)
        sem = semester_id or fetch_current_semester(sess, now=now)
        course_recs, sem_classes = _pull(sess, sem)

    summary = compute_attendance_summary(course_recs, sem_classes, semester_id=sem, now=now)
    summary["session"] = sess
    summary["semesterClasses"] = sem_classes
    return summary


def is_submit_success(res: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(res, dict):
        return False
    meta = res.get("meta") if isinstance(res.get("meta"), dict) else {}
    if meta.get("success") is False or res.get("data") is False:
        return False
    return meta.get("success") is True or res.get("data") is True or str(meta.get("statusCode") or "").strip() == "200"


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
        close_session(sess)
        sess = auth_fn(username, password)
        sem = semester_id or fetch_current_semester(sess, now=now)
        classes = fetch_daily_classes(sess, date_iso=target_date, semester_id=sem, now=now)

    return {
        "status": "status_only",
        "date_iso": target_date,
        "semester_id": sem,
        "classes": classes,
        "session": sess,
    }


def _is_session_expired_error(exc: Exception) -> bool:
    if not isinstance(exc, PortalError):
        return False
    low = str(exc).lower()
    return any(tok in low for tok in ("session expired", "http 301", "http 302", "http 401", "http 403", "unauth", "未登录"))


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
    verify: bool = True,
) -> Dict[str, Any]:
    """Authenticate, check attendance for date_iso (default today), sign in if open, and verify confirmation."""
    today_iso, time_hhmm, _, _ = get_kl_now(now)
    target_date = date_iso or today_iso
    auth_fn = login_fn or login_cas_http
    fetched = prefetched or fetch_classes_for_date(
        username,
        password,
        date_iso=target_date,
        session=session,
        semester_id=semester_id,
        login_fn=login_fn,
        now=now,
    )
    target_date = fetched.get("date_iso") or fetched.get("date") or target_date
    sess = fetched.get("session") or session
    sem = fetched.get("semester_id") or semester_id
    classes = fetched["classes"]
    if sess is None:
        fetched = fetch_classes_for_date(
            username,
            password,
            date_iso=target_date,
            session=session,
            semester_id=semester_id,
            login_fn=login_fn,
            now=now,
        )
        prefetched = None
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
        if isinstance(prefetched, dict) and prefetched.get("speculative"):
            return run_attendance_checkin(
                username,
                password,
                code=code,
                status_only=False,
                login_fn=login_fn,
                now=now,
                session=sess,
                semester_id=sem,
                date_iso=target_date,
                prefetched=None,
                target_setting_id=target_setting_id,
                verify=verify,
            )
        now_m = _to_minutes(time_hhmm)
        def _is_same_day(cls: Dict[str, Any]) -> bool:
            arr = str(cls.get("arrangeDate") or "").strip()[:10]
            return (not arr) or (arr == today_iso)

        def _is_in_progress_unsigned(cls: Dict[str, Any]) -> bool:
            if (
                not _is_same_day(cls)
                or is_signed_in(cls)
                or is_class_ended(cls, today_iso=today_iso, now_hhmm=time_hhmm)
                or is_not_applicable(cls)
                or is_on_leave(cls)
                or _is_truthy_flag(cls.get("teacherMarkedAbsentLocked"))
            ):
                return False
            s_m = _to_minutes(cls.get("startClassTime") or cls.get("startTime") or "")
            e_m = _to_minutes(cls.get("endClassTime") or cls.get("endTime") or "")
            return now_m >= 0 and s_m >= 0 and e_m >= 0 and s_m <= now_m <= e_m

        has_unsigned_now = any(_is_in_progress_unsigned(c) for c in classes)
        active_signed = (
            None
            if has_unsigned_now
            else next((c for c in classes if _is_same_day(c) and is_class_active_now(c, time_hhmm) and is_signed_in(c)), None)
        )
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
    reauthed_on_submit = False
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
            if (prefetched is not None or session is not None) and not reauthed_on_submit and _is_session_expired_error(exc):
                reauthed_on_submit = True
                try:
                    close_session(sess)
                    sess = auth_fn(username, password)
                    submit_res = submit_attendance(
                        sess,
                        setting_id=cls["settingId"],
                        room_number=cls.get("roomNumber") or "",
                        student_id=username,
                        code=code,
                    )
                except Exception as exc2:
                    err_msg = str(exc2)
            else:
                err_msg = str(exc)

        meta = (submit_res or {}).get("meta") if isinstance((submit_res or {}).get("meta"), dict) else {}
        results.append(
            {
                "courseCode": cls.get("courseCode") or "",
                "courseName": cls.get("courseName") or "",
                "roomName": cls.get("roomName") or "",
                "roomNumber": cls.get("roomNumber") or "",
                "settingId": cls["settingId"],
                "startClassTime": cls.get("startClassTime") or "",
                "endClassTime": cls.get("endClassTime") or "",
                "submitted": is_submit_success(submit_res),
                "verified": False,
                "message": str(meta.get("message") or err_msg or ""),
            }
        )

    any_submitted = any(r["submitted"] for r in results)
    if (
        isinstance(prefetched, dict)
        and prefetched.get("speculative")
        and not any_submitted
        and not any(any(k in str(r.get("message") or "").lower() for k in ("code", "pin", "验证码", "签到码", "口令")) for r in results)
    ):
        # Speculative 3-min cached settingId was rejected or stale: fall back cleanly to live query/opt.
        return run_attendance_checkin(
            username,
            password,
            code=code,
            status_only=False,
            login_fn=login_fn,
            now=now,
            session=sess,
            semester_id=sem,
            date_iso=target_date,
            prefetched=None,
            target_setting_id=target_setting_id,
            verify=verify,
        )
    if not verify and any_submitted:
        # Fast path: updateStuAttendance already confirmed success; avoid blocking on a 2nd query/opt RTT.
        # Callers can run fetch_daily_classes asynchronously to reconcile UI state.
        submitted_sids = {str(r["settingId"]) for r in results if r["submitted"] and r.get("settingId")}
        optimistic_classes = [
            (dict(c, attendanceStatus="1", signInStatus="1") if str(c.get("settingId") or "") in submitted_sids else dict(c))
            for c in classes
        ]
        succeeded = [r for r in results if r["submitted"]]
        failed = [r for r in results if not r["submitted"]]
        return {
            "status": "signed_in",
            "date_iso": target_date,
            "semester_id": sem,
            "results": succeeded + failed,
            "classes": optimistic_classes,
            "session": sess,
            "message": "",
            "needs_verify": True,
        }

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
    fail_msg = first_fail["message"] if first_fail else ""
    if not any_ok:
        low_fail = str(fail_msg or "").lower()
        is_pin_fail = any(k in low_fail for k in _PIN_ERROR_TOKENS) and not any(k in low_fail for k in _EXPLICIT_CLOSED_TOKENS)
        if refreshed and not is_pin_fail:
            still_open_refreshed = select_open_classes(
                refreshed,
                today_iso=today_iso,
                now_hhmm=time_hhmm,
                target_setting_id=target_setting_id,
            )
            if not still_open_refreshed:
                return {
                    "status": "none_open",
                    "date_iso": target_date,
                    "semester_id": sem,
                    "classes": refreshed,
                    "session": sess,
                    "reason": "closed",
                    "message": fail_msg,
                }
        closed_err = is_closed_or_ended_error(fail_msg)
        return {
            "status": "failed",
            "date_iso": target_date,
            "semester_id": sem,
            "results": ordered_results,
            "classes": refreshed or classes,
            "session": sess,
            "message": fail_msg,
            "closed": closed_err,
        }
    return {
        "status": "signed_in",
        "date_iso": target_date,
        "semester_id": sem,
        "results": ordered_results,
        "classes": refreshed or classes,
        "session": sess,
        "message": "",
    }

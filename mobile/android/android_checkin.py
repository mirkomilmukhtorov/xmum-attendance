#!/usr/bin/env python3
"""Standalone 1-file XMUM Attendance check-in for Android Termux + Termux:Widget (zero pip packages)."""
from __future__ import annotations

import datetime as _dt
import getpass
import gzip
import hashlib
import http.client
import http.cookiejar
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

APP_VERSION = "1.9.33"
REPO_SLUG = "mirkomilmukhtorov/xmum-attendance"
RELEASES_API_URL = f"https://api.github.com/repos/{REPO_SLUG}/releases/latest"
AP_REGISTRY_URL = "https://xmum-ap.149-118-48-80.sslip.io"
INSTALL_STATE_PATH = Path.home() / ".xmum-attendance-install.json"
AP_CACHE_PATH = Path.home() / ".xmum-attendance-room-aps.json"
SESSION_CACHE_PATH = Path.home() / ".xmum-attendance-session.json"
SESSION_CACHE_TTL_SEC = 4 * 3600.0
SEMESTER_CACHE_TTL_SEC = 14 * 86400.0
OPEN_CLASS_CACHE_TTL_SEC = 180.0
MIN_REPORT_SIGNAL_PCT = 55
UPDATE_CHECK_INTERVAL_SEC = 86400.0
ALLOWED_UPDATE_HOSTS = {
    "github.com",
    "api.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "raw.githubusercontent.com",
}
CAMPUS_SSIDS = {"student", "student-5g", "student 5g"}
_ROOM_RE = re.compile(r"^[A-Z0-9#._/\- ]{2,40}$")
_HEX_MAC_RE = re.compile(r"^[0-9a-f]{12}$")
# 02:00:00:00:00:00 is Android's redacted placeholder MAC when Location permission isn't granted
_FORBIDDEN_MACS = {"00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff", "02:00:00:00:00:00"}
_PIN_KEYWORDS = ("code", "pin", "验证码", "签到码", "口令")
_EXPLICIT_CLOSED_KEYWORDS = ("ended", "closed", "expired", "已结束", "已关闭", "已过期", "已停止")
_CLOSED_KEYWORDS = (
    "has ended", "already ended", "attendance ended", "ended", "closed", "expired",
    "not started", "not start", "not open", "not begun", "can no longer sign in",
    "no longer sign in", "cannot sign in", "not applicable", "marked this attendance as absent",
    "已结束", "考勤已结束", "签到已结束", "已关闭", "已过期", "已超时",
    "未开始", "未发起", "尚未开始", "不能再签到", "不可签到", "标记为缺勤", "已停止",
)
_OTHER_STATUS_NA = frozenset({"1", "2", "4", "5", "6"})

PUBLIC_EXPONENT = 0x010001
MODULUS = int(
    "00b5eeb166e069920e80bebd1fea4829d3d1f3216f2aabe79b6c47a3c18dcee5"
    "fd22c2e7ac519cab59198ece036dcf289ea8201e2a0b9ded307f8fb704136eae"
    "b670286f5ad44e691005ba9ea5af04ada5367cd724b5a26fdb5120cc95b64316"
    "04bd219c6b7d83a6f8f24b43918ea988a76f93c333aa5a20991493d4eb1117e7b1",
    16,
)
CHUNK_SIZE = 126

CAS_BASE = "https://cas.xmu.edu.my/lyuapServer"
ACAD_BASE = "https://acad.xmu.edu.my"
SHIRO_CAS_URL = f"{ACAD_BASE}/pc/shiro-cas"
TRY_LOGIN_URL = f"{ACAD_BASE}/pc/tryLoginUserInfo"
DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
MYT_TZ = _dt.timezone(_dt.timedelta(hours=8))
CRED_PATH = Path.home() / ".xmum-attendance.env"


def encrypt_cas_password(password: str) -> str:
    if not password:
        return ""
    clean = "".join(str(password).split())
    if not clean:
        return ""
    data = [ord(ch) & 0xFF for ch in clean]
    while len(data) % CHUNK_SIZE != 0:
        data.append(0)
    out = []
    for i in range(0, len(data), CHUNK_SIZE):
        block = int.from_bytes(bytes(data[i : i + CHUNK_SIZE]), "little")
        enc = pow(block, PUBLIC_EXPONENT, MODULUS)
        hex_len = ((enc.bit_length() - 1) // 16 + 1) * 4 if enc > 0 else 4
        out.append(f"{enc:0{hex_len}x}")
    return " ".join(out)


def termux_notify(title: str, body: str) -> None:
    if shutil.which("termux-notification"):
        try:
            subprocess.run(
                ["termux-notification", "--id", "xmum-att", "--title", title, "--content", body],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4,
                check=False,
            )
        except Exception:
            pass
    if shutil.which("termux-toast"):
        try:
            subprocess.run(
                ["termux-toast", f"{title}: {body}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4,
                check=False,
            )
        except Exception:
            pass


def load_creds() -> tuple[str, str]:
    u = os.environ.get("XMUM_USERNAME", "").strip().upper()
    p = os.environ.get("XMUM_CAS_PASSWORD") or os.environ.get("XMUM_PASSWORD") or ""
    if u and p:
        return u, p
    if CRED_PATH.is_file():
        vals = {}
        for line in CRED_PATH.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            v = v.strip()
            if v.startswith('"') and v.endswith('"'):
                try:
                    v = json.loads(v)
                except Exception:
                    v = v[1:-1]
            vals[k.strip()] = v
        u = str(vals.get("XMUM_USERNAME") or "").strip().upper()
        p = str(vals.get("XMUM_CAS_PASSWORD") or vals.get("XMUM_PASSWORD") or "")
        if u and p:
            return u, p
    return "", ""


def save_creds(username: str, password: str) -> None:
    clean_u = username.strip().upper()
    clean_p = password.replace("\r", "").replace("\n", "")
    CRED_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".xmum-cred-", dir=str(CRED_PATH.parent))
    try:
        try:
            os.chmod(tmp_name, 0o600)
        except Exception:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"XMUM_USERNAME={clean_u}\nXMUM_CAS_PASSWORD={json.dumps(clean_p)}\n")
        os.replace(tmp_name, CRED_PATH)
        try:
            os.chmod(CRED_PATH, 0o600)
        except Exception:
            pass
        clear_session_cache(clean_u)
    except Exception:
        try:
            os.unlink(tmp_name)
        except Exception:
            pass
        raise


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _SessionExpiredError(RuntimeError):
    """Raised when a cached Academic Portal session is rejected (301/302/401/403 or CAS redirect)."""


class _CookieResponseAdapter:
    def __init__(self, msg: Any) -> None:
        self._msg = msg

    def info(self) -> Any:
        return self._msg


def _enable_tcp_nodelay(conn: Any) -> None:
    sock = getattr(conn, "sock", None)
    if sock is not None and hasattr(sock, "setsockopt"):
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass


_SSL_CTX_LOCK = threading.Lock()
_SHARED_SSL_CTX: Optional[ssl.SSLContext] = None


def _get_ssl_ctx() -> ssl.SSLContext:
    global _SHARED_SSL_CTX
    if _SHARED_SSL_CTX is not None:
        return _SHARED_SSL_CTX
    with _SSL_CTX_LOCK:
        if _SHARED_SSL_CTX is None:
            _SHARED_SSL_CTX = ssl.create_default_context()
        return _SHARED_SSL_CTX


class _KeepAliveTransport:
    """Stdlib HTTP/1.1 keep-alive transport with CookieJar, gzip, TCP_NODELAY, and TLS pre-warming."""

    def __init__(self, timeout: float = 15.0):
        self.timeout = timeout
        self.cookie_jar = http.cookiejar.CookieJar()
        self.ctx = _get_ssl_ctx()
        self._pool_lock = threading.Lock()
        self._cookie_lock = threading.Lock()
        self._pool: Dict[Tuple[str, str, int], List[http.client.HTTPConnection]] = {}
        self._prewarm_events: Dict[Tuple[str, str, int], threading.Event] = {}
        self._closed = False

    def _new_conn(self, scheme: str, host: str, port: int) -> http.client.HTTPConnection:
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=self.timeout, context=self.ctx)
        return http.client.HTTPConnection(host, port, timeout=self.timeout)

    def prewarm(self, url: str) -> bool:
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
        conn = self._new_conn(scheme, host, port)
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
        t = threading.Thread(target=self.prewarm, args=(url,), daemon=True)
        t.start()
        return t

    def _checkout(self, scheme: str, host: str, port: int, *, force_new: bool = False) -> Tuple[http.client.HTTPConnection, bool]:
        if not force_new:
            key = (scheme, host, port)
            evt: Optional[threading.Event] = None
            with self._pool_lock:
                bucket = self._pool.get(key)
                if bucket:
                    return bucket.pop(), True
                evt = self._prewarm_events.get(key)
            if evt is not None:
                evt.wait(timeout=0.18)
                with self._pool_lock:
                    bucket = self._pool.get(key)
                    if bucket:
                        return bucket.pop(), True
        return self._new_conn(scheme, host, port), False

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

    def _drain(self, scheme: str, host: str, port: int) -> None:
        with self._pool_lock:
            stale = self._pool.pop((scheme, host, port), [])
        for c in stale:
            try:
                c.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._pool_lock:
            self._closed = True
            buckets = list(self._pool.values())
            self._pool.clear()
        for b in buckets:
            for c in b:
                try:
                    c.close()
                except Exception:
                    pass

    def request(
        self,
        url: str,
        method: str = "GET",
        headers: Optional[Dict[str, str]] = None,
        data: Optional[bytes] = None,
        retries: int = 3,
    ) -> Tuple[int, Dict[str, str], bytes]:
        parsed = urllib.parse.urlsplit(url)
        scheme = (parsed.scheme or "https").lower()
        host = parsed.hostname or ""
        if not host:
            raise RuntimeError(f"Network error: invalid URL {url}")
        port = parsed.port or (443 if scheme == "https" else 80)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"

        req_headers = dict(headers or {})
        low = {k.lower() for k in req_headers}
        if "connection" not in low:
            req_headers["Connection"] = "keep-alive"
        if "accept-encoding" not in low:
            req_headers["Accept-Encoding"] = "gzip"

        last_err: Optional[Exception] = None
        for attempt in range(max(1, retries)):
            cookie_req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
            with self._cookie_lock:
                self.cookie_jar.add_cookie_header(cookie_req)
            send_headers = dict(cookie_req.header_items())
            if data is not None and "content-length" not in {k.lower() for k in send_headers}:
                send_headers["Content-Length"] = str(len(data))

            for sock_try in range(2):
                conn, reused = self._checkout(scheme, host, port, force_new=(sock_try > 0))
                try:
                    if isinstance(conn, http.client.HTTPConnection) and conn.sock is None:
                        conn.connect()
                    _enable_tcp_nodelay(conn)
                    conn.request(method, target, body=data, headers=send_headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                    st = int(resp.status)
                    resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
                    with self._cookie_lock:
                        self.cookie_jar.extract_cookies(_CookieResponseAdapter(resp.msg), cookie_req)
                    if resp.will_close or resp_hdrs.get("connection", "").lower() == "close":
                        conn.close()
                    else:
                        self._checkin(scheme, host, port, conn)
                    if resp_hdrs.get("content-encoding", "").lower() == "gzip" and raw:
                        try:
                            raw = gzip.decompress(raw)
                        except Exception:
                            pass
                    return st, resp_hdrs, raw
                except (http.client.HTTPException, ConnectionResetError, BrokenPipeError, OSError) as err:
                    last_err = err
                    try:
                        conn.close()
                    except Exception:
                        pass
                    if reused and sock_try == 0 and not isinstance(err, (TimeoutError, ssl.SSLCertVerificationError)):
                        self._drain(scheme, host, port)
                        continue
                    break
            if attempt + 1 < max(1, retries):
                time.sleep(1.5)
        raise RuntimeError(f"Network error: {last_err}")

    def export_cookies(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        with self._cookie_lock:
            for c in self.cookie_jar:
                if not c.name or not c.value or c.value == "deleteMe":
                    continue
                out.append(
                    {
                        "name": str(c.name),
                        "value": str(c.value),
                        "domain": str(c.domain or "acad.xmu.edu.my"),
                        "domain_initial_dot": bool(c.domain_initial_dot),
                        "path": str(c.path or "/"),
                        "secure": bool(c.secure),
                        "expires": c.expires,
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
                exp = item.get("expires")
                try:
                    exp_int = int(exp) if exp is not None else None
                except (TypeError, ValueError):
                    exp_int = None
                self.cookie_jar.set_cookie(
                    http.cookiejar.Cookie(
                        version=0,
                        name=name,
                        value=val,
                        port=None,
                        port_specified=False,
                        domain=domain,
                        domain_specified=True,
                        domain_initial_dot=bool(item.get("domain_initial_dot", domain.startswith("."))),
                        path=str(item.get("path") or "/"),
                        path_specified=True,
                        secure=bool(item.get("secure", True)),
                        expires=exp_int,
                        discard=exp_int is None,
                        comment=None,
                        comment_url=None,
                        rest={},
                        rfc2109=False,
                    )
                )


def load_session_cache(
    username: str,
    *,
    cache_path: Path = SESSION_CACHE_PATH,
    now_ts: Optional[float] = None,
    today_iso: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    user = str(username or "").strip().upper()
    if not user:
        return None
    root = _load_json_file(cache_path)
    accounts = root.get("accounts") if isinstance(root.get("accounts"), dict) else {}
    entry = accounts.get(user)
    if not isinstance(entry, dict):
        return None
    ref_now = float(now_ts) if now_ts is not None else time.time()
    saved_at = float(entry.get("savedAt") or 0.0)
    sem_saved_at = float(entry.get("semesterSavedAt") or saved_at or 0.0)
    token = str(entry.get("authToken") or "").strip()
    sem_id = str(entry.get("semesterId") or "").strip()
    sess_valid = bool(token) and saved_at > 0.0 and 0.0 <= (ref_now - saved_at) <= SESSION_CACHE_TTL_SEC
    sem_valid = bool(sem_id) and sem_saved_at > 0.0 and 0.0 <= (ref_now - sem_saved_at) <= SEMESTER_CACHE_TTL_SEC
    if not sess_valid and not sem_valid:
        return None
    out: Dict[str, Any] = {
        "session_valid": sess_valid,
        "semester_id": sem_id if sem_valid else "",
    }
    if sess_valid:
        out["auth_token"] = token
        out["cookies"] = list(entry.get("cookies") or []) if isinstance(entry.get("cookies"), list) else []
        out["extra_headers"] = dict(entry.get("extraHeaders") or {}) if isinstance(entry.get("extraHeaders"), dict) else {}
        raw_open = entry.get("openClass")
        open_saved_at = float(entry.get("openClassSavedAt") or 0.0)
        if (
            isinstance(raw_open, dict)
            and raw_open.get("settingId")
            and open_saved_at > 0.0
            and 0.0 <= (ref_now - open_saved_at) <= OPEN_CLASS_CACHE_TTL_SEC
        ):
            open_date = str(raw_open.get("arrangeDate") or "").strip()[:10]
            if not today_iso or not open_date or open_date == str(today_iso).strip()[:10]:
                out["open_class"] = dict(raw_open)
    return out


def save_session_cache(
    username: str,
    *,
    auth_token: str = "",
    cookies: Optional[List[Dict[str, Any]]] = None,
    extra_headers: Optional[Dict[str, str]] = None,
    semester_id: str = "",
    open_class: Optional[Dict[str, Any]] = None,
    clear_open_class: bool = False,
    cache_path: Path = SESSION_CACHE_PATH,
    now_ts: Optional[float] = None,
) -> None:
    user = str(username or "").strip().upper()
    tok = str(auth_token or "").strip()
    sem = str(semester_id or "").strip()
    if not user or (not tok and not sem and open_class is None and not clear_open_class):
        return
    ref_now = int(now_ts if now_ts is not None else time.time())
    root = _load_json_file(cache_path)
    accounts = dict(root.get("accounts")) if isinstance(root.get("accounts"), dict) else {}
    entry = dict(accounts.get(user)) if isinstance(accounts.get(user), dict) else {}
    if tok:
        entry["authToken"] = tok
        entry["cookies"] = list(cookies or [])
        entry["extraHeaders"] = {str(k): str(v) for k, v in (extra_headers or {}).items() if k and v}
        entry["savedAt"] = ref_now
    if sem:
        entry["semesterId"] = sem
        entry["semesterSavedAt"] = ref_now
    if clear_open_class:
        entry.pop("openClass", None)
        entry.pop("openClassSavedAt", None)
    elif isinstance(open_class, dict) and str(open_class.get("settingId") or "").strip():
        entry["openClass"] = {
            "settingId": str(open_class.get("settingId") or "").strip(),
            "courseCode": str(open_class.get("courseCode") or "").strip(),
            "courseName": str(open_class.get("courseName") or "").strip(),
            "roomName": str(open_class.get("roomName") or "").strip(),
            "roomNumber": str(open_class.get("roomNumber") or open_class.get("roomIdRanges") or "").strip(),
            "arrangeDate": str(open_class.get("arrangeDate") or "").strip()[:10],
            "startClassTime": str(open_class.get("startClassTime") or open_class.get("startTime") or "").strip()[:5],
            "endClassTime": str(open_class.get("endClassTime") or open_class.get("endTime") or "").strip()[:5],
            "attendanceStatus": str(open_class.get("attendanceStatus") if open_class.get("attendanceStatus") is not None else "0").strip() or "0",
            "signInStatus": str(open_class.get("signInStatus") if open_class.get("signInStatus") is not None else "0").strip() or "0",
            "studentCourseSign": str(open_class.get("studentCourseSign") or "").strip(),
            "backGroundColor": str(open_class.get("backGroundColor") or "").strip(),
            "studentOtherStatus": str(open_class.get("studentOtherStatus") or "").strip(),
            "notEnrolled": bool(open_class.get("notEnrolled", False)),
            "attendanceMethod": str(open_class.get("attendanceMethod") or "").strip(),
            "attendanceStatusName": str(open_class.get("attendanceStatusName") or "").strip(),
        }
        entry["openClassSavedAt"] = ref_now
    accounts[user] = entry
    try:
        _save_json_file(cache_path, {"version": 1, "accounts": accounts})
    except Exception:
        pass


def clear_session_cache(username: Optional[str] = None, *, cache_path: Path = SESSION_CACHE_PATH) -> None:
    if not cache_path.is_file():
        return
    if not username:
        try:
            cache_path.unlink(missing_ok=True)
        except Exception:
            pass
        return
    user = str(username).strip().upper()
    try:
        root = _load_json_file(cache_path)
        accounts = dict(root.get("accounts")) if isinstance(root.get("accounts"), dict) else {}
        if user in accounts:
            accounts.pop(user, None)
            if accounts:
                _save_json_file(cache_path, {"version": 1, "accounts": accounts})
            else:
                cache_path.unlink(missing_ok=True)
    except Exception:
        pass


def _open_req(opener, url: str, method: str = "GET", headers=None, data: bytes | None = None, retries: int = 3):
    last_err: Exception | None = None
    for attempt in range(max(1, retries)):
        req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        try:
            with opener.open(req, timeout=15) as resp:
                return getattr(resp, "status", 200), resp.read()
        except urllib.error.HTTPError as err:
            return err.code, err.read() if err.fp else b""
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as err:
            last_err = err
            if attempt + 1 < retries:
                time.sleep(1.5)
    raise RuntimeError(f"Network error: {getattr(last_err, 'reason', last_err)}")


def _parse_json_resp(status: int, raw: bytes, label: str, *, allow_http_error: bool = False) -> Any:
    if not allow_http_error and (status < 200 or status >= 400):
        raise RuntimeError(f"{label} failed (HTTP {status})")
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{label} returned non-JSON response (HTTP {status})") from exc


def _status_code(row: dict) -> str:
    a = str(row.get("attendanceStatus") or "").strip()
    s = str(row.get("signInStatus") or "").strip()
    if a == "1" or s == "1":
        return "1"
    return a if a != "" else s


def _to_minutes(hhmm: str) -> int:
    parts = str(hhmm or "").strip().split(":")
    if len(parts) < 2:
        return -1
    try:
        return int(parts[0]) * 60 + int(parts[1][:2])
    except ValueError:
        return -1


def _is_truthy_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    return str(val or "").strip().lower() in ("1", "true", "yes", "y")


def _is_not_applicable(row: dict) -> bool:
    if not row:
        return False
    if _status_code(row) == "2":
        return True
    if _is_truthy_flag(row.get("notEnrolled")):
        return True
    return str(row.get("studentOtherStatus") or "").strip() in _OTHER_STATUS_NA


def _is_on_leave(row: dict) -> bool:
    if not row or _status_code(row) == "1":
        return False
    return str(row.get("studentOtherStatus") or "").strip() == "3"


def _is_attendance_closed(row: dict) -> bool:
    if not row:
        return False
    return str(row.get("studentCourseSign") or "").strip() == "2" or _is_truthy_flag(row.get("isEnd"))


def _is_class_time_ended(row: dict, today_iso: Optional[str] = None, now_hhmm: Optional[str] = None) -> bool:
    if not row:
        return False
    if str(row.get("backGroundColor") or "").strip() == "2":
        return True
    arrange_date = str(row.get("arrangeDate") or "").strip()[:10]
    if today_iso is None and now_hhmm is None and not arrange_date:
        return False
    now_kl = _dt.datetime.now(MYT_TZ)
    ref_date = str(today_iso or now_kl.strftime("%Y-%m-%d")).strip()[:10]
    ref_hhmm = str(now_hhmm or now_kl.strftime("%H:%M")).strip()
    if arrange_date and ref_date:
        if arrange_date < ref_date:
            return True
        if arrange_date > ref_date:
            return False
    end_m = _to_minutes(row.get("endClassTime") or row.get("endTime") or "")
    now_m = _to_minutes(ref_hhmm)
    return end_m >= 0 and now_m >= 0 and now_m > end_m


def _is_class_ended(row: dict, today_iso: Optional[str] = None, now_hhmm: Optional[str] = None) -> bool:
    if not row:
        return False
    if _is_attendance_closed(row):
        return True
    return _is_class_time_ended(row, today_iso=today_iso, now_hhmm=now_hhmm)


def _is_closed_or_ended_error(msg: str) -> bool:
    low = str(msg or "").strip().lower()
    if not low:
        return False
    if any(k in low for k in _PIN_KEYWORDS) and not any(k in low for k in _EXPLICIT_CLOSED_KEYWORDS):
        return False
    return any(k in low for k in _CLOSED_KEYWORDS)


def _is_open_for_student(row: dict, today_iso: Optional[str] = None, now_hhmm: Optional[str] = None) -> bool:
    if not row or not row.get("settingId"):
        return False
    st = _status_code(row)
    if st in ("1", "2"):
        return False
    if _is_not_applicable(row) or _is_on_leave(row):
        return False
    if _is_truthy_flag(row.get("teacherMarkedAbsentLocked")):
        return False
    if _is_class_ended(row, today_iso=today_iso, now_hhmm=now_hhmm):
        return False
    if st == "" and (
        str(row.get("backGroundColor") or "").strip() != ""
        or str(row.get("studentCourseSign") or "").strip() != ""
        or str(row.get("attendanceStatusName") or "").strip() != ""
    ):
        return False
    arrange_date = str(row.get("arrangeDate") or "").strip()[:10]
    if arrange_date:
        ref_date = str(today_iso or _dt.datetime.now(MYT_TZ).strftime("%Y-%m-%d")).strip()[:10]
        if ref_date and arrange_date > ref_date:
            return False
    return True


def _summarize_today_status(classes: List[dict], today_iso: Optional[str] = None, now_hhmm: Optional[str] = None) -> str:
    rows = list(classes or [])
    now_kl = _dt.datetime.now(MYT_TZ)
    ref_date = str(today_iso or now_kl.strftime("%Y-%m-%d")).strip()[:10]
    ref_hhmm = str(now_hhmm or now_kl.strftime("%H:%M")).strip()
    open_cls = [c for c in rows if _is_open_for_student(c, today_iso=ref_date, now_hhmm=ref_hhmm)]
    if open_cls:
        return f"{len(open_cls)} open"
    if not rows:
        return "No open attendance"
    relevant = [c for c in rows if not _is_not_applicable(c) and not _is_on_leave(c)]
    if relevant and all(_status_code(c) == "1" for c in relevant):
        return "All signed in"
    now_m = _to_minutes(ref_hhmm)

    def _is_ongoing(c: dict) -> bool:
        if _is_class_time_ended(c, today_iso=ref_date, now_hhmm=ref_hhmm):
            return False
        bg = str(c.get("backGroundColor") or "").strip()
        if bg == "1":
            return True
        if bg == "0":
            return False
        s_m = _to_minutes(c.get("startClassTime") or c.get("startTime") or "")
        e_m = _to_minutes(c.get("endClassTime") or c.get("endTime") or "")
        return now_m >= 0 and s_m >= 0 and e_m >= 0 and s_m <= now_m <= e_m

    if any(
        _status_code(c) != "1" and (_is_attendance_closed(c) or _is_truthy_flag(c.get("teacherMarkedAbsentLocked"))) and _is_ongoing(c)
        for c in relevant
    ):
        return "Attendance closed"
    if relevant and all(
        _status_code(c) == "1" or _is_class_ended(c, today_iso=ref_date, now_hhmm=ref_hhmm) or _is_truthy_flag(c.get("teacherMarkedAbsentLocked"))
        for c in relevant
    ):
        any_missed = any(
            _status_code(c) != "1" and (bool(c.get("settingId")) or _is_attendance_closed(c) or _is_truthy_flag(c.get("teacherMarkedAbsentLocked")))
            for c in relevant
        )
        return "Attendance ended" if any_missed else "All classes ended"
    if any(_status_code(c) != "1" and _is_ongoing(c) for c in relevant):
        return "Attendance not open yet"
    return "No open attendance"


def _prioritize_open_classes(open_cls: List[dict], now_hhmm: str) -> List[dict]:
    items = list(open_cls or [])
    if len(items) <= 1:
        return items
    now_m = _to_minutes(now_hhmm)
    if now_m < 0:
        return items

    def _key(indexed: Tuple[int, dict]) -> Tuple[int, int, int]:
        idx, cls = indexed
        start_m = _to_minutes(cls.get("startClassTime") or cls.get("startTime") or "")
        end_m = _to_minutes(cls.get("endClassTime") or cls.get("endTime") or "")
        if start_m >= 0 and end_m >= 0:
            if start_m <= now_m <= end_m:
                return (0, -start_m, idx)
            if now_m < start_m:
                return (1, start_m, idx)
            return (2, -end_m, idx)
        return (3, 0, idx)

    return [c for _, c in sorted(enumerate(items), key=_key)]


def _is_class_active_now(cls: dict, now_hhmm: str) -> bool:
    now_m = _to_minutes(now_hhmm)
    start_m = _to_minutes(cls.get("startClassTime") or cls.get("startTime") or "")
    end_m = _to_minutes(cls.get("endClassTime") or cls.get("endTime") or "")
    if now_m < 0 or start_m < 0 or end_m < 0:
        return False
    return (start_m - 5) <= now_m <= (end_m + 5)


def normalize_room_name(raw: Any) -> str:
    cleaned = re.sub(r"\s+", " ", str(raw or "").strip().upper())
    return cleaned if _ROOM_RE.match(cleaned) else ""


def normalize_bssid(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text or "redacted" in text.lower() or "unknown" in text.lower():
        return ""
    if ":" in text or "-" in text:
        parts = [p for p in re.split(r"[:\-]", text) if p]
        if len(parts) == 6 and all(re.match(r"^[0-9a-fA-F]{1,2}$", p) for p in parts):
            hex_only = "".join(p.zfill(2).lower() for p in parts)
        else:
            hex_only = re.sub(r"[^0-9a-fA-F]", "", text).lower()
    else:
        hex_only = re.sub(r"[^0-9a-fA-F]", "", text).lower()
    if not _HEX_MAC_RE.match(hex_only):
        return ""
    mac = ":".join(hex_only[i : i + 2] for i in range(0, 12, 2))
    return "" if mac in _FORBIDDEN_MACS else mac


def bssid_physical_ap_base(raw: Any) -> str:
    mac = normalize_bssid(raw)
    if not mac:
        return ""
    parts = mac.split(":")
    base_octet = int(parts[5], 16) & 0xE0
    return f"{':'.join(parts[:5])}:{base_octet:02x}"


def is_same_physical_ap(bssid_a: Any, bssid_b: Any) -> bool:
    base_a = bssid_physical_ap_base(bssid_a)
    if not base_a:
        return False
    return base_a == bssid_physical_ap_base(bssid_b)


def is_campus_ssid(ssid: Any) -> bool:
    return str(ssid or "").strip().lower() in CAMPUS_SSIDS


def rssi_to_signal_pct(rssi: Any) -> Optional[int]:
    if rssi is None or str(rssi).strip() == "":
        return None
    try:
        dbm = float(rssi)
    except (TypeError, ValueError):
        return None
    if dbm >= 0 or dbm < -120:
        return None
    return max(0, min(100, int(round(2.0 * (dbm + 100.0)))))


def parse_termux_wifi_info(raw_text: str) -> Dict[str, Any]:
    """Parse `termux-wifi-connectioninfo` JSON into normalized SSID/BSSID/band/signal."""
    try:
        data = json.loads(str(raw_text or "{}"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    raw_ssid = str(data.get("ssid") or "").strip().strip('"')
    if raw_ssid.lower() in ("<unknown ssid>", "unknown", "none"):
        raw_ssid = ""
    raw_bssid = str(data.get("bssid") or "").strip()
    bssid = normalize_bssid(raw_bssid)
    redacted = (not bssid) and (raw_bssid.lower() == "02:00:00:00:00:00" or "unknown" in raw_bssid.lower())
    sig_pct = rssi_to_signal_pct(data.get("rssi"))
    band = ""
    try:
        freq = int(data.get("frequency_mhz") or 0)
        if freq >= 5900:
            band = "6 GHz"
        elif freq >= 4900:
            band = "5 GHz"
        elif 2400 <= freq <= 2500:
            band = "2.4 GHz"
    except (TypeError, ValueError):
        pass
    if not band and "5g" in raw_ssid.lower():
        band = "5 GHz"
    return {
        "ssid": raw_ssid[:64],
        "bssid": bssid,
        "band": band,
        "signal_pct": sig_pct,
        "redacted": redacted,
    }


def get_termux_wifi_info(
    run_fn: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
) -> Dict[str, Any]:
    """Read Android Wi-Fi details via Termux:API when installed (graceful no-op otherwise)."""
    if run_fn is None and not shutil.which("termux-wifi-connectioninfo"):
        return {}
    try:
        if run_fn is not None:
            rc, out, _ = run_fn(["termux-wifi-connectioninfo"])
        else:
            proc = subprocess.run(["termux-wifi-connectioninfo"], capture_output=True, text=True, timeout=4, check=False)
            rc, out = proc.returncode, proc.stdout or ""
        if rc == 0 and out.strip():
            return parse_termux_wifi_info(out)
    except Exception:
        pass
    return {}


def _load_json_file(path: Path) -> Dict[str, Any]:
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
    return {}


_JSON_FILE_LOCK = threading.Lock()


def _save_json_file(path: Path, data: Dict[str, Any], *, merge_disk: bool = False) -> None:
    with _JSON_FILE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = data
        if merge_disk and path.is_file():
            try:
                disk = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(disk, dict):
                    merged = dict(disk)
                    merged.update(data)
                    payload = merged
            except Exception:
                pass
        fd, tmp_name = tempfile.mkstemp(prefix=".xmum-", suffix=".tmp", dir=str(path.parent))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, indent=2))
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
            tmp.replace(path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            raise


def _registry_base(override: Optional[str] = None) -> str:
    raw = str(override or os.environ.get("XMUM_AP_REGISTRY_URL") or AP_REGISTRY_URL).strip().rstrip("/")
    return raw or AP_REGISTRY_URL


def _http_get_json(url: str, timeout: float = 3.5) -> Tuple[int, bytes]:
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": f"xmum-attendance-android/{APP_VERSION}"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return int(getattr(resp, "status", 200)), resp.read()


def _http_post_json(url: str, payload: Dict[str, Any], timeout: float = 3.5) -> Tuple[int, bytes]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"xmum-attendance-android/{APP_VERSION}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return int(getattr(resp, "status", 200)), resp.read()


def check_room_ap_match(
    room_name: str,
    wifi_info: Dict[str, Any],
    *,
    sync_enabled: bool = True,
    registry_url: Optional[str] = None,
    cache_path: Path = AP_CACHE_PATH,
    fetch_fn: Optional[Callable[[str, float], Tuple[int, bytes]]] = None,
) -> Dict[str, Any]:
    norm_room = normalize_room_name(room_name)
    ssid = str((wifi_info or {}).get("ssid") or "").strip()
    bssid = normalize_bssid((wifi_info or {}).get("bssid"))
    if ssid and not is_campus_ssid(ssid):
        return {"status": "off_campus", "matched": False, "bssid": bssid, "roomName": norm_room}
    if not bssid:
        return {"status": "unavailable", "matched": False, "bssid": "", "roomName": norm_room}
    if not norm_room:
        return {"status": "unknown", "matched": False, "bssid": bssid, "roomName": ""}

    cache = _load_json_file(cache_path)
    entries = cache.setdefault(norm_room, []) if isinstance(cache.get(norm_room), list) else []
    cache[norm_room] = entries
    known = {normalize_bssid(item.get("bssid")) for item in entries if isinstance(item, dict)} - {""}
    exact_other_room = any(
        other_room != norm_room
        and isinstance(other_entries, list)
        and any(isinstance(item, dict) and normalize_bssid(item.get("bssid")) == bssid for item in other_entries)
        for other_room, other_entries in cache.items()
    )
    if bssid in known or (not exact_other_room and any(is_same_physical_ap(bssid, k) for k in known)):
        return {"status": "matched", "matched": True, "bssid": bssid, "roomName": norm_room}

    if sync_enabled:
        getter = fetch_fn or _http_get_json
        try:
            url = f"{_registry_base(registry_url)}/api/v1/rooms/{urllib.parse.quote(norm_room, safe='')}"
            status, raw = getter(url, 3.5)
            if int(status) == 200:
                aps = json.loads(raw.decode("utf-8")).get("aps") or []
                dirty = False
                for item in aps:
                    mac = normalize_bssid(item.get("bssid")) if isinstance(item, dict) else ""
                    if mac and mac not in known:
                        known.add(mac)
                        entries.append(
                            {
                                "roomName": norm_room,
                                "bssid": mac,
                                "ssid": str(item.get("ssid") or "").strip(),
                                "band": str(item.get("band") or "").strip(),
                                "maxSignalPct": item.get("maxSignalPct"),
                                "seenCount": int(item.get("seenCount") or 1),
                            }
                        )
                        dirty = True
                if dirty:
                    _save_json_file(cache_path, cache)
        except Exception:
            pass

    if not known:
        return {"status": "unknown", "matched": False, "bssid": bssid, "roomName": norm_room}
    if bssid in known or (not exact_other_room and any(is_same_physical_ap(bssid, k) for k in known)):
        return {"status": "matched", "matched": True, "bssid": bssid, "roomName": norm_room}
    return {"status": "different_ap", "matched": False, "bssid": bssid, "roomName": norm_room}


def report_verified_room_ap(
    room_name: str,
    wifi_info: Dict[str, Any],
    *,
    sync_enabled: bool = True,
    min_signal_pct: int = MIN_REPORT_SIGNAL_PCT,
    registry_url: Optional[str] = None,
    cache_path: Path = AP_CACHE_PATH,
    post_fn: Optional[Callable[[str, Dict[str, Any], float], Tuple[int, bytes]]] = None,
) -> Dict[str, Any]:
    norm_room = normalize_room_name(room_name)
    norm_bssid = normalize_bssid((wifi_info or {}).get("bssid"))
    ssid = str((wifi_info or {}).get("ssid") or "").strip()
    if not norm_room or not norm_bssid:
        return {"recorded_local": False, "synced": False, "reason": "missing_room_or_bssid"}
    if ssid and not is_campus_ssid(ssid):
        return {"recorded_local": False, "synced": False, "reason": "off_campus_ssid"}
    sig = (wifi_info or {}).get("signal_pct")
    if isinstance(sig, int) and sig < min_signal_pct:
        return {"recorded_local": False, "synced": False, "reason": "weak_signal"}

    band = str((wifi_info or {}).get("band") or "").strip()
    cache = _load_json_file(cache_path)
    entries = cache.setdefault(norm_room, []) if isinstance(cache.get(norm_room), list) else []
    cache[norm_room] = entries
    matched_entry = next((e for e in entries if isinstance(e, dict) and normalize_bssid(e.get("bssid")) == norm_bssid), None)
    if matched_entry is not None:
        if ssid:
            matched_entry["ssid"] = ssid
        if band:
            matched_entry["band"] = band
        if isinstance(sig, int):
            prev = matched_entry.get("maxSignalPct")
            matched_entry["maxSignalPct"] = max(prev, sig) if isinstance(prev, int) else sig
        matched_entry["seenCount"] = int(matched_entry.get("seenCount") or 1) + 1
    else:
        entries.append({"roomName": norm_room, "bssid": norm_bssid, "ssid": ssid, "band": band, "maxSignalPct": sig, "seenCount": 1})
    _save_json_file(cache_path, cache)

    if not sync_enabled:
        return {"recorded_local": True, "synced": False, "roomName": norm_room, "bssid": norm_bssid}

    payload: Dict[str, Any] = {"roomName": norm_room, "bssid": norm_bssid, "ssid": ssid, "band": band}
    if sig is not None:
        payload["signalPct"] = sig
    poster = post_fn or _http_post_json
    try:
        status, _ = poster(f"{_registry_base(registry_url)}/api/v1/rooms/report", payload, 3.5)
        return {"recorded_local": True, "synced": int(status) == 200, "roomName": norm_room, "bssid": norm_bssid}
    except Exception:
        return {"recorded_local": True, "synced": False, "roomName": norm_room, "bssid": norm_bssid}


def parse_version(tag: str) -> Tuple[int, ...]:
    clean = str(tag or "").strip().lstrip("vV")
    parts: List[int] = []
    for seg in clean.split("."):
        m = re.match(r"(\d+)", seg)
        if not m:
            break
        parts.append(int(m.group(1)))
    return tuple(parts) if parts else (0,)


def is_newer_version(latest: str, current: str) -> bool:
    a, b = parse_version(latest), parse_version(current)
    n = max(len(a), len(b))
    return (a + (0,) * (n - len(a))) > (b + (0,) * (n - len(b)))


def is_allowed_update_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
    except Exception:
        return False
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    return host in ALLOWED_UPDATE_HOSTS or host.endswith(".githubusercontent.com")


def is_valid_android_script_payload(code: str) -> bool:
    text = str(code or "")
    if len(text) < 4000 or len(text) > 500000:
        return False
    if not (
        text.startswith("#!/usr/bin/env python3")
        and re.search(r"(?m)^APP_VERSION\s*=", text)
        and re.search(r"(?m)^def encrypt_cas_password\(", text)
        and re.search(r"(?m)^def main\(", text)
        and re.search(r'(?m)^if __name__ == "__main__":', text)
    ):
        return False
    try:
        compile(text, "<android_checkin_update>", "exec")
    except (SyntaxError, ValueError):
        return False
    return True


class _AllowedUpdateRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not is_allowed_update_url(resolved):
            raise ValueError(f"Blocked redirect to untrusted host: {resolved}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download_update_text(url: str, timeout: float = 12.0) -> str:
    if not is_allowed_update_url(url):
        raise ValueError("Untrusted update URL")
    req = urllib.request.Request(url, headers={"User-Agent": f"xmum-attendance-android/{APP_VERSION}"}, method="GET")
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        _AllowedUpdateRedirect(),
    )
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read()
        cl_hdr = resp.headers.get("Content-Length") if getattr(resp, "headers", None) else None
        if cl_hdr:
            try:
                expected_len = int(str(cl_hdr).strip())
                if expected_len > 0 and len(raw) != expected_len:
                    raise IOError(f"Truncated update download ({len(raw)}/{expected_len} bytes)")
            except ValueError:
                pass
        return raw.decode("utf-8")


def check_and_apply_self_update(
    *,
    current_version: str = APP_VERSION,
    force: bool = False,
    state_path: Path = INSTALL_STATE_PATH,
    script_path: Optional[Path] = None,
    fetch_release_fn: Optional[Callable[[str, float], Tuple[int, bytes]]] = None,
    download_fn: Optional[Callable[[str, float], str]] = None,
    now_fn: Callable[[], float] = time.time,
) -> Dict[str, Any]:
    """Check GitHub Releases (at most once per 24h unless force=True) and atomically update android_checkin.py."""
    state = _load_json_file(state_path)
    now_ts = float(now_fn())
    last_check = float(state.get("lastUpdateCheckAt") or 0.0)
    if not force and last_check > 0 and (now_ts - last_check) < UPDATE_CHECK_INTERVAL_SEC:
        return {"updated": False, "reason": "throttled", "current_version": current_version}

    fetcher = fetch_release_fn or _http_get_json
    try:
        status, raw = fetcher(RELEASES_API_URL, 4.0)
        if int(status) != 200:
            return {"updated": False, "reason": f"http_{status}", "current_version": current_version}
        rel = json.loads(raw.decode("utf-8"))
        if not isinstance(rel, dict):
            return {"updated": False, "reason": "network_error", "current_version": current_version}
    except Exception:
        return {"updated": False, "reason": "network_error", "current_version": current_version}

    try:
        _save_json_file(state_path, {"lastUpdateCheckAt": now_ts}, merge_disk=True)
    except Exception:
        pass

    tag = str(rel.get("tag_name") or "").strip()
    if not tag or not is_newer_version(tag, current_version):
        return {"updated": False, "reason": "up_to_date", "current_version": current_version, "latest_tag": tag}

    asset_url = ""
    expected_sha256 = ""
    for asset in rel.get("assets") or []:
        if isinstance(asset, dict) and asset.get("name") == "android_checkin.py":
            cand = str(asset.get("browser_download_url") or "").strip()
            if is_allowed_update_url(cand):
                asset_url = cand
                digest = str(asset.get("digest") or "").strip()
                if digest.lower().startswith("sha256:"):
                    hex_part = digest.split(":", 1)[1].strip().lower()
                    if len(hex_part) == 64 and all(ch in "0123456789abcdef" for ch in hex_part):
                        expected_sha256 = hex_part
            break
    if not asset_url:
        return {"updated": False, "reason": "missing_or_untrusted_asset", "current_version": current_version, "latest_tag": tag}

    downloader = download_fn or _download_update_text
    try:
        code = downloader(asset_url, 12.0)
    except Exception:
        return {"updated": False, "reason": "download_error", "current_version": current_version, "latest_tag": tag}

    if expected_sha256:
        actual_sha256 = hashlib.sha256(str(code).encode("utf-8")).hexdigest().lower()
        if actual_sha256 != expected_sha256:
            return {"updated": False, "reason": "checksum_mismatch", "current_version": current_version, "latest_tag": tag}

    if not is_valid_android_script_payload(code):
        return {"updated": False, "reason": "invalid_payload", "current_version": current_version, "latest_tag": tag}

    target = script_path or Path(__file__).resolve()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".xmum-upd-", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(code)
            os.chmod(tmp_name, 0o755)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except Exception:
                pass
            raise
    except Exception:
        return {"updated": False, "reason": "write_failed", "current_version": current_version, "latest_tag": tag}

    new_ver = tag.lstrip("vV")
    try:
        _save_json_file(state_path, {"lastUpdatedTo": new_ver, "lastUpdatedAt": now_ts}, merge_disk=True)
    except Exception:
        pass
    return {"updated": True, "version": new_ver, "tag": tag, "previous_version": current_version}


def parse_query_classes_response(payload: Any) -> List[Dict[str, Any]]:
    """Validate attendance query/opt response so transient portal errors never look like an empty schedule."""
    if not isinstance(payload, dict):
        raise RuntimeError("Academic API returned invalid response on attendance query/opt")
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    if meta.get("success") is False:
        raise RuntimeError(str(meta.get("message") or "Academic API returned success=false"))
    status_code = meta.get("statusCode")
    if status_code not in (None, "", 200, "200"):
        raise RuntimeError(str(meta.get("message") or f"Academic API statusCode {status_code}"))
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("Academic API returned invalid data payload on attendance query/opt")
    records = data.get("records") or data.get("list") or data.get("rows") or []
    if not isinstance(records, list):
        raise RuntimeError("Academic API returned non-list records on attendance query/opt")
    return records


def send_active_heartbeat(sync_enabled: bool = True) -> None:
    if not sync_enabled:
        return
    try:
        state = {}
        if INSTALL_STATE_PATH.is_file():
            try:
                raw = json.loads(INSTALL_STATE_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    state = raw
            except Exception:
                state = {}
        install_id = str(state.get("installId") or "").strip().lower()
        if len(install_id) != 36 or install_id.count("-") != 4:
            install_id = str(uuid.uuid4())
        now_ts = time.time()
        last_ts = float(state.get("lastHeartbeatAt") or 0.0)
        if last_ts > 0 and (now_ts - last_ts) < 86400.0 and state.get("lastHeartbeatVersion") == APP_VERSION:
            return
        base = str(os.environ.get("XMUM_AP_REGISTRY_URL") or AP_REGISTRY_URL).strip().rstrip("/")
        payload = json.dumps({"installId": install_id, "platform": "android", "appVersion": APP_VERSION}).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/api/v1/heartbeat",
            data=payload,
            method="POST",
            headers={"Content-Type": "application/json", "User-Agent": f"xmum-attendance-android/{APP_VERSION}"},
        )
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            if getattr(resp, "status", 200) == 200:
                _save_json_file(
                    INSTALL_STATE_PATH,
                    {"installId": install_id, "lastHeartbeatAt": now_ts, "lastHeartbeatVersion": APP_VERSION},
                    merge_disk=True,
                )
    except Exception:
        pass


def main() -> int:
    args = sys.argv[1:]
    reset = "--reset" in args
    no_ap_sync = "--no-ap-sync" in args
    force_update = "--update" in args
    pin = ""
    for i, a in enumerate(args):
        if a in ("--code", "-c") and i + 1 < len(args):
            pin = args[i + 1].strip()
        elif not a.startswith("-") and not pin:
            pin = a.strip()

    if force_update:
        upd = check_and_apply_self_update(force=True)
        if upd.get("updated"):
            msg = f"Updated to v{upd['version']} (credentials preserved)."
        elif upd.get("reason") == "up_to_date":
            msg = f"Already up to date (v{APP_VERSION})."
        else:
            msg = f"Could not update right now ({upd.get('reason')})."
        print(msg)
        termux_notify("XMUM Attendance", msg)
        return 0

    if not no_ap_sync:
        threading.Thread(target=send_active_heartbeat, args=(True,), daemon=True).start()

    if reset and CRED_PATH.exists():
        CRED_PATH.unlink()
        clear_session_cache()

    username, password = load_creds()
    if not username or not password:
        if not sys.stdin.isatty():
            print("Missing credentials. Run in Termux once to save.", file=sys.stderr)
            return 1
        print("First-time XMUM Attendance setup (saved locally with chmod 600):")
        username = input("  XMUM Student ID (e.g. CST2309001): ").strip().upper()
        password = getpass.getpass("  XMUM CAS Password (hidden): ")
        if not username or not password:
            print("Student ID and password are required.", file=sys.stderr)
            return 1
        save_creds(username, password)
        print(f"Saved to {CRED_PATH}\n")

    # Fetch Termux Wi-Fi info in background so Android IPC never adds latency to check-in
    wifi_box: Dict[str, Any] = {"info": {}}
    wifi_done = threading.Event()

    def _load_wifi_bg() -> None:
        try:
            wifi_box["info"] = get_termux_wifi_info()
        finally:
            wifi_done.set()

    threading.Thread(target=_load_wifi_bg, daemon=True).start()

    def _get_wifi_now(wait_sec: float = 0.0) -> Dict[str, Any]:
        if wait_sec > 0:
            wifi_done.wait(timeout=wait_sec)
        return dict(wifi_box["info"])

    transport = _KeepAliveTransport(timeout=15.0)
    # Kick off acad.xmu.edu.my TLS handshake immediately while creds/session hydrate
    transport.prewarm_async(ACAD_BASE)

    def _build_api_headers(auth_tok: str, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        hdrs = {
            "User-Agent": DESKTOP_UA,
            "Accept": "application/json, text/plain, */*",
            "Origin": ACAD_BASE,
            "Referer": f"{ACAD_BASE}/mobile/",
            "gatewayappid": "ly-cea-mlxyjw-mobile",
            "originflag": "1",
            "X-Requested-With": "XMLHttpRequest",
            "Authorization": str(auth_tok),
            "Content-Type": "application/json;charset=UTF-8",
        }
        for k, v in (extra or {}).items():
            if k and v:
                hdrs[str(k)] = str(v)
        return hdrs

    def _authenticate_cas() -> Tuple[str, Dict[str, str]]:
        # Overlap acad.xmu.edu.my TLS handshake while POST cas.xmu.edu.my/v1/tickets runs
        transport.prewarm_async(ACAD_BASE)
        form = urllib.parse.urlencode(
            {
                "username": username,
                "password": encrypt_cas_password(password),
                "service": SHIRO_CAS_URL,
                "loginType": "",
                "id": "",
                "code": "",
                "otpcode": "",
            }
        ).encode("utf-8")
        st, _, raw = transport.request(
            f"{CAS_BASE}/v1/tickets",
            method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Requested-With": "XMLHttpRequest",
                "loginToken": "loginToken",
                "User-Agent": DESKTOP_UA,
            },
            data=form,
        )
        t_json = _parse_json_resp(st, raw, "CAS login", allow_http_error=True)
        if not isinstance(t_json, dict):
            raise RuntimeError(f"Invalid CAS response (HTTP {st})")
        t_data = t_json.get("data") if isinstance(t_json.get("data"), dict) else {}
        t_meta = t_json.get("meta") if isinstance(t_json.get("meta"), dict) else {}
        err_code = str(t_data.get("code") or t_json.get("code") or t_meta.get("code") or "").strip().upper()
        if err_code in ("PASSERROR", "NOUSER", "USERLOCK", "USERDISABLED"):
            clear_session_cache(username)
            raise PermissionError("CAS rejected login. Run with --reset to update password.")
        if st >= 400:
            raise RuntimeError(f"CAS login failed (HTTP {st})")
        ticket = t_json.get("ticket") or t_data.get("ticket")
        if not ticket:
            raise RuntimeError(f"CAS ticket missing (HTTP {st})")

        shiro_st, _, _ = transport.request(
            f"{SHIRO_CAS_URL}?ticket={urllib.parse.quote(str(ticket))}",
            headers={"User-Agent": DESKTOP_UA},
        )
        if shiro_st >= 400:
            raise RuntimeError(f"Academic Portal CAS validation failed (HTTP {shiro_st})")
        info_st, _, info_raw = transport.request(
            f"{TRY_LOGIN_URL}?_t={int(time.time())}",
            method="POST",
            headers={
                "User-Agent": DESKTOP_UA,
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "X-Requested-With": "XMLHttpRequest",
                "gatewayappid": "ly-cea-mlxyjwxt",
                "gatewayserviceid": "ly-cea-mlxyjwxt",
            },
            data=b"",
        )
        info_root = _parse_json_resp(info_st, info_raw, "Academic Portal user info")
        info = info_root.get("data") if isinstance(info_root, dict) and isinstance(info_root.get("data"), dict) else {}
        tok = ""
        for c in transport.cookie_jar:
            if c.name == "Authorization" and c.value and c.value != "deleteMe":
                tok = c.value
                break
        tok = tok or info.get("authorization") or info.get("tokenId") or info.get("accessToken") or ""
        if not tok:
            raise RuntimeError("Academic Portal session initialization failed")
        extra = {"loginuserid": str(info["userId"])} if info.get("userId") else {}
        return str(tok), extra

    def _acad_request(url: str, *, method: str = "GET", headers: Dict[str, str], data: Optional[bytes] = None, retries: int = 2) -> Tuple[int, bytes]:
        st, resp_hdrs, raw = transport.request(url, method=method, headers=headers, data=data, retries=retries)
        loc = str(resp_hdrs.get("location") or "").lower()
        if st in (301, 302, 401, 403) or "cas.xmu.edu.my" in loc:
            raise _SessionExpiredError(f"Academic session expired (HTTP {st})")
        return st, raw

    try:
        now_kl = _dt.datetime.now(MYT_TZ)
        date_iso = now_kl.strftime("%Y-%m-%d")
        inferred_sem = f"{now_kl.year}/09" if now_kl.month >= 9 else (f"{now_kl.year - 1}/09" if now_kl.month == 1 else (f"{now_kl.year}/02" if now_kl.month <= 3 else f"{now_kl.year}/04"))

        cached_sess = load_session_cache(username, today_iso=date_iso)
        used_cached_sess = False
        token = ""
        extra_hdrs: Dict[str, str] = {}
        sem = ""
        cached_open_cls: Optional[Dict[str, Any]] = None

        if isinstance(cached_sess, dict):
            if cached_sess.get("semester_id"):
                sem = str(cached_sess["semester_id"])
            if cached_sess.get("session_valid") and cached_sess.get("auth_token"):
                token = str(cached_sess["auth_token"])
                extra_hdrs = dict(cached_sess.get("extra_headers") or {})
                transport.import_cookies(list(cached_sess.get("cookies") or []))
                used_cached_sess = True
                oc_raw = cached_sess.get("open_class")
                if isinstance(oc_raw, dict) and _is_open_for_student(oc_raw, today_iso=date_iso, now_hhmm=now_kl.strftime("%H:%M")):
                    cached_open_cls = dict(oc_raw)

        if not token:
            token, extra_hdrs = _authenticate_cas()
        api_headers = _build_api_headers(token, extra_hdrs)

        # Ultra-fast 1-POST cold path: if a fresh (<3m) open settingId is cached with a warm session, submit first.
        if used_cached_sess and sem and cached_open_cls is not None:
            spec_body: Dict[str, Any] = {
                "menuType": "4",
                "settingId": str(cached_open_cls["settingId"]),
                "roomNumber": str(cached_open_cls.get("roomNumber") or ""),
                "studentId": username,
                "attendanceStatus": "1",
                "modifySource": "2",
            }
            if pin:
                spec_body["quickResponse"] = pin
            try:
                s_st, s_raw = _acad_request(
                    f"{ACAD_BASE}/mobile/api/jwxt-ktkq/mobile/attendanceStudent/updateStuAttendance?_t={int(time.time()*1000)}",
                    method="POST",
                    headers=api_headers,
                    data=json.dumps(spec_body).encode("utf-8"),
                    retries=1,
                )
                s_json = _parse_json_resp(s_st, s_raw, "Attendance submit")
                s_meta = s_json.get("meta") if isinstance(s_json, dict) and isinstance(s_json.get("meta"), dict) else {}
                s_ok = (
                    isinstance(s_json, dict)
                    and s_meta.get("success") is not False
                    and s_json.get("data") is not False
                    and (
                        s_meta.get("success") is True
                        or s_json.get("data") is True
                        or str(s_meta.get("statusCode") or "").strip() == "200"
                    )
                )
                if s_ok:
                    save_session_cache(username, clear_open_class=True)
                    lbl = f"{cached_open_cls.get('courseCode') or ''} {cached_open_cls.get('courseName') or 'Class'}".strip()
                    rlbl = cached_open_cls.get("roomName") or cached_open_cls.get("roomNumber") or "Campus"
                    msg = f"Signed in: {lbl} ({rlbl})"
                    print(msg)
                    termux_notify("XMUM Attendance", msg)
                    report_verified_room_ap(cached_open_cls.get("roomName") or "", _get_wifi_now(wait_sec=1.5), sync_enabled=not no_ap_sync)
                    try:
                        upd = check_and_apply_self_update(force=False)
                        if upd.get("updated"):
                            print(f"Auto-updated Android script to v{upd['version']}.")
                    except Exception:
                        pass
                    return 0
            except Exception:
                pass
            save_session_cache(username, clear_open_class=True)

        def _fetch_semester() -> str:
            res_sem = inferred_sem
            try:
                _, sem_raw = _acad_request(
                    f"{ACAD_BASE}/mobile/api/jwxt-jcsj/common/semester/selectXnXqListTy?_t={int(time.time()*1000)}",
                    headers=api_headers,
                    retries=1,
                )
                sem_root = json.loads(sem_raw.decode("utf-8", errors="replace"))
                sem_data = sem_root.get("data") if isinstance(sem_root, dict) else None
                if isinstance(sem_data, str) and sem_data.strip():
                    res_sem = sem_data.strip()
                elif isinstance(sem_data, list):
                    matched_sem = ""
                    for r in sem_data:
                        if not isinstance(r, dict):
                            continue
                        flag = r.get("sfdqxq")
                        if flag is True or str(flag or "").strip() == "1":
                            matched_sem = str(r.get("semester") or r.get("semesterId") or "").strip()
                            if matched_sem:
                                break
                    if not matched_sem:
                        for r in sem_data:
                            if not isinstance(r, dict):
                                continue
                            ksrq = str(r.get("ksrq") or "").strip()[:10]
                            jsrq = str(r.get("jsrq") or "").strip()[:10]
                            if ksrq and jsrq and ksrq <= date_iso <= jsrq:
                                matched_sem = str(r.get("semester") or r.get("semesterId") or "").strip()
                                if matched_sem:
                                    break
                    if matched_sem:
                        res_sem = matched_sem
            except _SessionExpiredError:
                raise
            except Exception:
                pass
            return res_sem

        if not sem:
            try:
                sem = _fetch_semester()
            except _SessionExpiredError:
                if used_cached_sess:
                    token, extra_hdrs = _authenticate_cas()
                    api_headers = _build_api_headers(token, extra_hdrs)
                    used_cached_sess = False
                    sem = _fetch_semester()
                else:
                    sem = inferred_sem

        def query_classes():
            payload = json.dumps({"pageNo": 1, "pageSize": 1000, "param": {"menuType": "4", "arrangeDate": date_iso, "semesterId": sem}}).encode("utf-8")
            q_st, r = _acad_request(
                f"{ACAD_BASE}/mobile/api/jwxt-ktkq/mobile/attendanceStudent/query/opt?_t={int(time.time()*1000)}",
                method="POST",
                headers=api_headers,
                data=payload,
                retries=(1 if used_cached_sess else 2),
            )
            return parse_query_classes_response(_parse_json_resp(q_st, r, "Class schedule query"))

        def maybe_bg_update():
            try:
                upd = check_and_apply_self_update(force=False)
                if upd.get("updated"):
                    print(f"Auto-updated Android script to v{upd['version']}.")
                    termux_notify("XMUM Attendance Updated", f"Auto-updated to v{upd['version']} (credentials preserved).")
            except Exception:
                pass

        try:
            classes = query_classes()
        except (_SessionExpiredError, RuntimeError) as q_exc:
            if used_cached_sess and not str(q_exc).startswith("Network error:"):
                token, extra_hdrs = _authenticate_cas()
                api_headers = _build_api_headers(token, extra_hdrs)
                used_cached_sess = False
                if not sem:
                    sem = _fetch_semester()
                classes = query_classes()
            else:
                raise

        if not used_cached_sess or not (isinstance(cached_sess, dict) and cached_sess.get("semester_id")):
            save_session_cache(
                username,
                auth_token=token,
                cookies=transport.export_cookies(),
                extra_headers=extra_hdrs,
                semester_id=sem,
            )

        now_hhmm = _dt.datetime.now(MYT_TZ).strftime("%H:%M")
        open_cls = _prioritize_open_classes(
            [c for c in classes if _is_open_for_student(c, today_iso=date_iso, now_hhmm=now_hhmm)],
            now_hhmm,
        )
        if not open_cls:
            now_m = _to_minutes(now_hhmm)
            has_unsigned_now = any(
                (not str(c.get("arrangeDate") or "").strip()[:10] or str(c.get("arrangeDate") or "").strip()[:10] == date_iso)
                and _status_code(c) != "1"
                and not _is_class_ended(c, today_iso=date_iso, now_hhmm=now_hhmm)
                and not _is_not_applicable(c)
                and not _is_on_leave(c)
                and not _is_truthy_flag(c.get("teacherMarkedAbsentLocked"))
                and now_m >= 0
                and _to_minutes(c.get("startClassTime") or c.get("startTime") or "") >= 0
                and _to_minutes(c.get("startClassTime") or c.get("startTime") or "") <= now_m <= _to_minutes(c.get("endClassTime") or c.get("endTime") or "")
                for c in classes
            )
            active_signed = [] if has_unsigned_now else [c for c in classes if _is_class_active_now(c, now_hhmm) and _status_code(c) == "1"]
            if active_signed:
                c = active_signed[0]
                msg = f"Already signed in: {c.get('courseCode') or ''} {c.get('courseName') or ''}".strip()
                print(msg)
                termux_notify("XMUM Attendance", msg)
                report_verified_room_ap(c.get("roomName") or "", _get_wifi_now(wait_sec=1.5), sync_enabled=not no_ap_sync)
            else:
                idle_lbl = _summarize_today_status(classes, today_iso=date_iso, now_hhmm=now_hhmm)
                msg = "No open attendance slot right now." if idle_lbl == "No open attendance" else f"{idle_lbl}."
                print(msg)
                termux_notify("XMUM Attendance", msg)
            maybe_bg_update()
            return 0

        # Use local AP cache only (0 network calls) to break ties when multiple classes are open
        if len(open_cls) > 1:
            wifi_peek = _get_wifi_now(wait_sec=0.05)
            if wifi_peek.get("bssid"):
                first_local = check_room_ap_match(open_cls[0].get("roomName") or "", wifi_peek, sync_enabled=False)
                if first_local.get("status") != "matched":
                    for i in range(1, len(open_cls)):
                        alt_local = check_room_ap_match(open_cls[i].get("roomName") or "", wifi_peek, sync_enabled=False)
                        if alt_local.get("status") == "matched":
                            open_cls.insert(0, open_cls.pop(i))
                            break

        primary_err = ""
        primary_is_pin_err = False
        primary_refreshed: List[dict] = []
        primary_room_label = open_cls[0].get("roomName") or open_cls[0].get("roomNumber") or "Campus"

        for idx, cls in enumerate(open_cls):
            label = f"{cls.get('courseCode') or ''} {cls.get('courseName') or 'Class'}".strip()
            room_label = cls.get("roomName") or cls.get("roomNumber") or "Campus"

            body = {
                "menuType": "4",
                "settingId": str(cls["settingId"]),
                "roomNumber": str(cls.get("roomNumber") or cls.get("roomIdRanges") or ""),
                "studentId": username,
                "attendanceStatus": "1",
                "modifySource": "2",
            }
            if pin:
                body["quickResponse"] = pin

            def submit_once() -> dict:
                sub_st, sub_raw = _acad_request(
                    f"{ACAD_BASE}/mobile/api/jwxt-ktkq/mobile/attendanceStudent/updateStuAttendance?_t={int(time.time()*1000)}",
                    method="POST",
                    headers=api_headers,
                    data=json.dumps(body).encode("utf-8"),
                    retries=1,
                )
                parsed = _parse_json_resp(sub_st, sub_raw, "Attendance submit")
                return parsed if isinstance(parsed, dict) else {}

            sub_json: Dict[str, Any] = {}
            submit_err = ""
            try:
                sub_json = submit_once()
            except _SessionExpiredError:
                if used_cached_sess:
                    token, extra_hdrs = _authenticate_cas()
                    api_headers = _build_api_headers(token, extra_hdrs)
                    used_cached_sess = False
                    save_session_cache(
                        username,
                        auth_token=token,
                        cookies=transport.export_cookies(),
                        extra_headers=extra_hdrs,
                        semester_id=sem,
                    )
                    try:
                        sub_json = submit_once()
                    except Exception as sub_exc2:
                        submit_err = str(sub_exc2)
                else:
                    submit_err = "Academic session expired"
            except Exception as sub_exc:
                submit_err = str(sub_exc)
            meta = sub_json.get("meta") if isinstance(sub_json.get("meta"), dict) else {}
            err_msg = str(meta.get("message") or submit_err or "")
            is_pin_err = any(k in err_msg.lower() for k in _PIN_KEYWORDS) and not any(k in err_msg.lower() for k in _EXPLICIT_CLOSED_KEYWORDS)
            if (
                (meta.get("success") is False or sub_json.get("data") is False)
                and not pin
                and sys.stdin
                and sys.stdin.isatty()
                and is_pin_err
            ):
                pin = input(f"Enter attendance PIN/code for {label}: ").strip()
                if pin:
                    body["quickResponse"] = pin
                    try:
                        sub_json = submit_once()
                        submit_err = ""
                    except Exception as sub_exc:
                        sub_json = {}
                        submit_err = str(sub_exc)
                    meta = sub_json.get("meta") if isinstance(sub_json.get("meta"), dict) else {}
                    err_msg = str(meta.get("message") or submit_err or "")
                    is_pin_err = any(k in err_msg.lower() for k in _PIN_KEYWORDS)

            submitted_ok = (
                bool(sub_json)
                and meta.get("success") is not False
                and sub_json.get("data") is not False
                and (
                    meta.get("success") is True
                    or sub_json.get("data") is True
                    or str(meta.get("statusCode") or "").strip() == "200"
                )
            )
            verified = False
            refreshed: List[dict] = []
            if not submitted_ok:
                try:
                    refreshed = query_classes()
                except Exception:
                    refreshed = []
                verified = any(str(r.get("settingId") or "") == str(cls["settingId"]) and _status_code(r) == "1" for r in refreshed)
            if verified or submitted_ok:
                save_session_cache(username, clear_open_class=True)
                msg = f"Signed in: {label} ({room_label})"
                print(msg)
                termux_notify("XMUM Attendance", msg)
                report_verified_room_ap(cls.get("roomName") or "", _get_wifi_now(wait_sec=1.5), sync_enabled=not no_ap_sync)
                maybe_bg_update()
                return 0

            if idx == 0 or is_pin_err:
                primary_err = err_msg
                primary_is_pin_err = is_pin_err
                primary_refreshed = refreshed
                primary_room_label = room_label
            if is_pin_err:
                break

        err_msg = primary_err
        is_pin_err = primary_is_pin_err
        room_label = primary_room_label
        is_closed_err = _is_closed_or_ended_error(err_msg)
        closed_by_refresh = (
            bool(primary_refreshed)
            and not is_pin_err
            and not any(_is_open_for_student(r, today_iso=date_iso, now_hhmm=now_hhmm) for r in primary_refreshed)
        )
        if closed_by_refresh or is_closed_err:
            save_session_cache(username, clear_open_class=True)
            idle_lbl = _summarize_today_status(primary_refreshed or classes, today_iso=date_iso, now_hhmm=now_hhmm)
            msg = err_msg or (f"{idle_lbl}." if idle_lbl != "No open attendance" else "Attendance closed.")
            print(msg)
            termux_notify("XMUM Attendance", msg)
            maybe_bg_update()
            return 0
        save_session_cache(username, open_class=open_cls[0])
        wifi_info = _get_wifi_now(wait_sec=1.5)
        ap_match = (
            check_room_ap_match(open_cls[0].get("roomName") or "", wifi_info, sync_enabled=not no_ap_sync)
            if not is_pin_err
            else {}
        )
        if not is_pin_err and ap_match.get("status") == "different_ap":
            bssid_str = ap_match.get("bssid") or ""
            err_msg = (
                f"{err_msg} (Different Wi-Fi AP {bssid_str} instead of {room_label} — toggle Wi-Fi off/on once seated.)"
                if err_msg
                else f"Different Wi-Fi AP ({bssid_str}) instead of {room_label} — toggle Wi-Fi off/on once seated."
            )
        elif not is_pin_err and ap_match.get("status") == "off_campus":
            err_msg = err_msg or f"Not connected to Student / Student-5G Wi-Fi (currently on {wifi_info.get('ssid')})."
        else:
            err_msg = err_msg or "Connect to Student / Student-5G Wi-Fi in the classroom."
        print(f"Failed: {err_msg}", file=sys.stderr)
        termux_notify("XMUM Attendance Failed", err_msg)
        maybe_bg_update()
        return 1
    except PermissionError as exc:
        msg = str(exc)
        print(msg, file=sys.stderr)
        termux_notify("XMUM Attendance Error", msg)
        return 1
    except Exception as exc:
        msg = str(exc)
        print(f"Error: {msg}", file=sys.stderr)
        termux_notify("XMUM Attendance Error", msg)
        return 1
    finally:
        transport.close()


if __name__ == "__main__":
    sys.exit(main())

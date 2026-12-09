#!/usr/bin/env python3
"""Standalone 1-file XMUM Attendance check-in for Android Termux + Termux:Widget (zero pip packages)."""
from __future__ import annotations

import datetime as _dt
import getpass
import http.cookiejar
import json
import os
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

APP_VERSION = "1.6.6"
AP_REGISTRY_URL = "https://xmum-ap.149-118-48-80.sslip.io"
INSTALL_STATE_PATH = Path.home() / ".xmum-attendance-install.json"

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
    data = [ord(ch) for ch in clean]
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
        subprocess.run(
            ["termux-notification", "--id", "xmum-att", "--title", title, "--content", body],
            check=False,
        )
    if shutil.which("termux-toast"):
        subprocess.run(["termux-toast", f"{title}: {body}"], check=False)


def load_creds() -> tuple[str, str]:
    u = os.environ.get("XMUM_USERNAME", "").strip().upper()
    p = (os.environ.get("XMUM_CAS_PASSWORD") or os.environ.get("XMUM_PASSWORD") or "").strip()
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
        p = str(vals.get("XMUM_CAS_PASSWORD") or vals.get("XMUM_PASSWORD") or "").strip()
        if u and p:
            return u, p
    return "", ""


def save_creds(username: str, password: str) -> None:
    clean_u = username.strip().upper()
    clean_p = password.replace("\r", "").replace("\n", "")
    CRED_PATH.write_text(
        f"XMUM_USERNAME={clean_u}\nXMUM_CAS_PASSWORD={json.dumps(clean_p)}\n",
        encoding="utf-8",
    )
    try:
        os.chmod(CRED_PATH, 0o600)
    except Exception:
        pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_req(opener, url: str, method: str = "GET", headers=None, data: bytes | None = None, retries: int = 3):
    last_err: Exception | None = None
    for attempt in range(max(1, retries)):
        req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        try:
            with opener.open(req, timeout=15) as resp:
                return getattr(resp, "status", 200), resp.read()
        except urllib.error.HTTPError as err:
            return err.code, err.read() if err.fp else b""
        except urllib.error.URLError as err:
            last_err = err
            if attempt + 1 < retries:
                time.sleep(1.5)
    raise RuntimeError(f"Network error: {getattr(last_err, 'reason', last_err)}")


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


def _is_class_active_now(cls: dict, now_hhmm: str) -> bool:
    now_m = _to_minutes(now_hhmm)
    start_m = _to_minutes(cls.get("startClassTime") or cls.get("startTime") or "")
    end_m = _to_minutes(cls.get("endClassTime") or cls.get("endTime") or "")
    if now_m < 0 or start_m < 0 or end_m < 0:
        return False
    return (start_m - 5) <= now_m <= (end_m + 5)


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
            state["installId"] = install_id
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
                state["lastHeartbeatAt"] = now_ts
                state["lastHeartbeatVersion"] = APP_VERSION
                INSTALL_STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")
                try:
                    os.chmod(INSTALL_STATE_PATH, 0o600)
                except Exception:
                    pass
    except Exception:
        pass


def main() -> int:
    args = sys.argv[1:]
    reset = "--reset" in args
    no_ap_sync = "--no-ap-sync" in args
    pin = ""
    for i, a in enumerate(args):
        if a in ("--code", "-c") and i + 1 < len(args):
            pin = args[i + 1].strip()
        elif not a.startswith("-") and not pin:
            pin = a.strip()

    if not no_ap_sync:
        threading.Thread(target=send_active_heartbeat, args=(True,), daemon=True).start()

    if reset and CRED_PATH.exists():
        CRED_PATH.unlink()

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

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        urllib.request.HTTPCookieProcessor(jar),
        _NoRedirect(),
    )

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

    try:
        st, raw = _open_req(
            opener,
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
        t_json = json.loads(raw.decode("utf-8"))
        err_code = (t_json.get("data") or {}).get("code") if isinstance(t_json.get("data"), dict) else None
        if err_code in ("PASSERROR", "NOUSER", "USERLOCK", "USERDISABLED"):
            msg = "CAS rejected login. Run with --reset to update password."
            print(msg, file=sys.stderr)
            termux_notify("XMUM Attendance Error", msg)
            return 1

        ticket = t_json.get("ticket") or (t_json.get("data") or {}).get("ticket")
        if not ticket:
            raise RuntimeError(f"CAS ticket missing (HTTP {st})")

        _open_req(opener, f"{SHIRO_CAS_URL}?ticket={urllib.parse.quote(ticket)}", headers={"User-Agent": DESKTOP_UA})
        _, info_raw = _open_req(
            opener,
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
        info = json.loads(info_raw.decode("utf-8")).get("data") or {}
        token = ""
        for c in jar:
            if c.name == "Authorization" and c.value and c.value != "deleteMe":
                token = c.value
                break
        token = token or info.get("authorization") or info.get("tokenId") or info.get("accessToken") or ""
        if not token:
            raise RuntimeError("Academic Portal session initialization failed")

        api_headers = {
            "User-Agent": DESKTOP_UA,
            "Accept": "application/json, text/plain, */*",
            "Origin": ACAD_BASE,
            "Referer": f"{ACAD_BASE}/mobile/",
            "gatewayappid": "ly-cea-mlxyjw-mobile",
            "originflag": "1",
            "X-Requested-With": "XMLHttpRequest",
            "Authorization": str(token),
            "Content-Type": "application/json;charset=UTF-8",
        }
        if info.get("userId"):
            api_headers["loginuserid"] = str(info["userId"])

        now_kl = _dt.datetime.now(MYT_TZ)
        date_iso = now_kl.strftime("%Y-%m-%d")
        sem = f"{now_kl.year}/09" if now_kl.month >= 9 else (f"{now_kl.year - 1}/09" if now_kl.month == 1 else (f"{now_kl.year}/02" if now_kl.month <= 3 else f"{now_kl.year}/04"))

        _, sem_raw = _open_req(opener, f"{ACAD_BASE}/mobile/api/jwxt-jcsj/common/semester/selectXnXqListTy?_t={int(time.time()*1000)}", headers=api_headers)
        try:
            sem_data = json.loads(sem_raw.decode("utf-8")).get("data")
            if isinstance(sem_data, list):
                for r in sem_data:
                    if str(r.get("sfdqxq") or "") == "1" or (str(r.get("ksrq") or "")[:10] <= date_iso <= str(r.get("jsrq") or "")[:10]):
                        sem = str(r.get("semester") or r.get("semesterId") or sem).strip()
                        break
        except Exception:
            pass

        def query_classes():
            payload = json.dumps({"pageNo": 1, "pageSize": 1000, "param": {"menuType": "4", "arrangeDate": date_iso, "semesterId": sem}}).encode("utf-8")
            _, r = _open_req(opener, f"{ACAD_BASE}/mobile/api/jwxt-ktkq/mobile/attendanceStudent/query/opt?_t={int(time.time()*1000)}", method="POST", headers=api_headers, data=payload)
            return (json.loads(r.decode("utf-8")).get("data") or {}).get("records") or []

        classes = query_classes()
        open_cls = [c for c in classes if c.get("settingId") and _status_code(c) not in ("1", "2")]
        if not open_cls:
            now_hhmm = _dt.datetime.now(MYT_TZ).strftime("%H:%M")
            active_signed = [c for c in classes if _is_class_active_now(c, now_hhmm) and _status_code(c) == "1"]
            if active_signed:
                c = active_signed[0]
                msg = f"Already signed in: {c.get('courseCode') or ''} {c.get('courseName') or ''}".strip()
            else:
                msg = "No open attendance slot right now."
            print(msg)
            termux_notify("XMUM Attendance", msg)
            return 0

        cls = open_cls[0]
        label = f"{cls.get('courseCode') or ''} {cls.get('courseName') or 'Class'}".strip()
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
            _, sub_raw = _open_req(
                opener,
                f"{ACAD_BASE}/mobile/api/jwxt-ktkq/mobile/attendanceStudent/updateStuAttendance?_t={int(time.time()*1000)}",
                method="POST",
                headers=api_headers,
                data=json.dumps(body).encode("utf-8"),
                retries=1,
            )
            return json.loads(sub_raw.decode("utf-8"))

        sub_json = submit_once()
        meta = sub_json.get("meta") or {}
        err_msg = str(meta.get("message") or "")
        if (
            (meta.get("success") is False or sub_json.get("data") is False)
            and not pin
            and sys.stdin
            and sys.stdin.isatty()
            and any(k in err_msg.lower() for k in ("code", "pin", "验证码", "签到码", "口令"))
        ):
            pin = input(f"Enter attendance PIN/code for {label}: ").strip()
            if pin:
                body["quickResponse"] = pin
                sub_json = submit_once()
                meta = sub_json.get("meta") or {}
                err_msg = str(meta.get("message") or "")

        refreshed = query_classes()
        verified = any(str(r.get("settingId") or "") == str(cls["settingId"]) and _status_code(r) == "1" for r in refreshed)
        if verified or meta.get("success") is True or sub_json.get("data") is True:
            msg = f"Signed in: {label} ({cls.get('roomName') or 'Campus'})"
            print(msg)
            termux_notify("XMUM Attendance", msg)
            return 0

        err_msg = err_msg or "Connect to Student / Student-5G Wi-Fi in the classroom."
        print(f"Failed: {err_msg}", file=sys.stderr)
        termux_notify("XMUM Attendance Failed", err_msg)
        return 1
    except Exception as exc:
        msg = str(exc)
        print(f"Error: {msg}", file=sys.stderr)
        termux_notify("XMUM Attendance Error", msg)
        return 1


if __name__ == "__main__":
    sys.exit(main())

"""Pure-stdlib Srun3000 captive portal client for XMUM 'Student' open campus Wi-Fi."""
from __future__ import annotations

import hashlib
import hmac
import json
import sys
import threading
import time
import urllib.parse
from typing import Any, Callable, Dict, Optional

from .client import HttpTransport

SRUN_BASE_URL = "https://srun.xmu.edu.my"
SRUN_AC_ID = "2"
SRUN_N = 200
SRUN_TYPE = 1
SRUN_ENC = "srun_bx1"
SRUN_B64_ALPHA = "LVoJPiCN2R8G90yg+hmFHuacZ1OWMnrsSTXkYpUq/3dlbfKwv6xztjI7DeBE45QA"
_SRUN_STD_B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_SRUN_B64_TABLE = str.maketrans(_SRUN_STD_B64, SRUN_B64_ALPHA)


def is_open_campus_ssid(ssid: str) -> bool:
    """Return True for XMUM's open captive-portal 'Student' SSID (not 5G 802.1X)."""
    low = str(ssid or "").strip().lower()
    return low == "student"


def is_enterprise_campus_ssid(ssid: str) -> bool:
    """Return True for XMUM's 802.1X WPA2-Enterprise 'Student-5G' SSID."""
    low = str(ssid or "").strip().lower()
    return low in ("student-5g", "student 5g") or (low.startswith("student") and "5g" in low)


def srun_custom_base64(data: bytes) -> str:
    """Encode raw bytes using Srun3000's custom jquery-base64 alphabet."""
    import base64

    return base64.b64encode(data).decode("ascii").translate(_SRUN_B64_TABLE)


def _srun_pack(text: str, include_len: bool) -> list[int]:
    codes = [ord(ch) & 0xFF for ch in text]
    n = len(codes)
    out: list[int] = []
    for i in range(0, n, 4):
        w = codes[i]
        if i + 1 < n:
            w |= codes[i + 1] << 8
        if i + 2 < n:
            w |= codes[i + 2] << 16
        if i + 3 < n:
            w |= codes[i + 3] << 24
        out.append(w & 0xFFFFFFFF)
    if include_len:
        out.append(n & 0xFFFFFFFF)
    return out


def _srun_unpack(words: list[int]) -> bytes:
    buf = bytearray()
    for w in words:
        buf.append(w & 0xFF)
        buf.append((w >> 8) & 0xFF)
        buf.append((w >> 16) & 0xFF)
        buf.append((w >> 24) & 0xFF)
    return bytes(buf)


def srun_xencode(text: str, key: str) -> bytes:
    """Modified XXTEA matching srun.xmu.edu.my Portal.js `_encodeUserInfo` byte-for-byte."""
    if not text:
        return b""
    v = _srun_pack(text, True)
    k = _srun_pack(key, False)
    while len(k) < 4:
        k.append(0)

    n = len(v) - 1
    z = v[n]
    c = 0x9E3779B9
    q = 6 + 52 // (n + 1)
    d = 0

    while q > 0:
        q -= 1
        d = (d + c) & 0xFFFFFFFF
        e = (d >> 2) & 3
        for p in range(n):
            y = v[p + 1]
            m = ((z >> 5) ^ ((y << 2) & 0xFFFFFFFF))
            m = (m + (((y >> 3) ^ ((z << 4) & 0xFFFFFFFF)) ^ (d ^ y))) & 0xFFFFFFFF
            m = (m + (k[(p & 3) ^ e] ^ z)) & 0xFFFFFFFF
            z = v[p] = (v[p] + m) & 0xFFFFFFFF
        p = n
        y = v[0]
        m = ((z >> 5) ^ ((y << 2) & 0xFFFFFFFF))
        m = (m + (((y >> 3) ^ ((z << 4) & 0xFFFFFFFF)) ^ (d ^ y))) & 0xFFFFFFFF
        m = (m + (k[(p & 3) ^ e] ^ z)) & 0xFFFFFFFF
        z = v[n] = (v[n] + m) & 0xFFFFFFFF

    return _srun_unpack(v)


def srun_hmd5(password: str, token: str) -> str:
    """Compute lowercase hex HMAC-MD5(key=token, msg=password) matching blueimp-md5(password, token)."""
    return hmac.new(token.encode("utf-8"), password.encode("utf-8"), hashlib.md5).hexdigest()


def srun_encode_info(
    *,
    username: str,
    password: str,
    ip: str,
    token: str,
    ac_id: str = SRUN_AC_ID,
    enc_ver: str = SRUN_ENC,
) -> str:
    """Compute `{SRBX1}...` encrypted user info parameter."""
    payload = json.dumps(
        {
            "username": username,
            "password": password,
            "ip": ip,
            "acid": str(ac_id),
            "enc_ver": enc_ver,
        },
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return "{SRBX1}" + srun_custom_base64(srun_xencode(payload, token))


def srun_chksum(
    *,
    token: str,
    username: str,
    hmd5: str,
    ac_id: str,
    ip: str,
    info: str,
    n: int = SRUN_N,
    type_: int = SRUN_TYPE,
) -> str:
    """Compute lowercase hex SHA-1 checksum matching Portal.js `_loginAccount`."""
    raw = (
        f"{token}{username}"
        f"{token}{hmd5}"
        f"{token}{ac_id}"
        f"{token}{ip}"
        f"{token}{n}"
        f"{token}{type_}"
        f"{token}{info}"
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _parse_jsonp(raw: str) -> Dict[str, Any]:
    text = str(raw or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    lpar = text.find("(")
    rpar = text.rfind(")")
    if lpar >= 0 and rpar > lpar:
        parsed = json.loads(text[lpar + 1 : rpar])
        return parsed if isinstance(parsed, dict) else {}
    return {}


_SRUN_TRANSPORT_LOCK = threading.Lock()
_SRUN_TRANSPORT: Optional[HttpTransport] = None


def _get_srun_transport(timeout: float) -> HttpTransport:
    global _SRUN_TRANSPORT
    with _SRUN_TRANSPORT_LOCK:
        if _SRUN_TRANSPORT is None:
            _SRUN_TRANSPORT = HttpTransport(timeout=timeout)
        else:
            _SRUN_TRANSPORT.timeout = timeout
        return _SRUN_TRANSPORT


def _default_srun_get(url: str, timeout: float = 6.0) -> str:
    tr = _get_srun_transport(timeout)
    _, _, raw = tr.request(
        url,
        method="GET",
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            "Referer": f"{SRUN_BASE_URL}/srun_portal_pc?ac_id={SRUN_AC_ID}&theme=pro",
        },
    )
    return raw.decode("utf-8", errors="replace")


def _jsonp_call(
    path: str,
    params: Dict[str, Any],
    *,
    base_url: str = SRUN_BASE_URL,
    timeout: float = 6.0,
    get_fn: Callable[[str, float], str] = _default_srun_get,
) -> Dict[str, Any]:
    ts_ms = int(time.time() * 1000)
    q = dict(params)
    q.setdefault("callback", f"jQuery11240000000000000000_{ts_ms}")
    q.setdefault("_", str(ts_ms))
    url = f"{base_url.rstrip('/')}{path}?{urllib.parse.urlencode(q)}"
    return _parse_jsonp(get_fn(url, timeout))


def get_srun_user_info(
    *,
    ip: str = "",
    base_url: str = SRUN_BASE_URL,
    timeout: float = 5.0,
    get_fn: Callable[[str, float], str] = _default_srun_get,
) -> Dict[str, Any]:
    """Query `/cgi-bin/rad_user_info` to see who is currently authenticated on Student Wi-Fi."""
    params: Dict[str, Any] = {}
    if ip:
        params["ip"] = ip
    res = _jsonp_call("/cgi-bin/rad_user_info", params, base_url=base_url, timeout=timeout, get_fn=get_fn)
    online = str(res.get("error") or "").strip().lower() == "ok"
    user_name = str(res.get("user_name") or "").strip()
    online_ip = str(res.get("online_ip") or res.get("client_ip") or ip or "").strip()
    return {
        "online": online,
        "username": user_name,
        "ip": online_ip,
        "error": str(res.get("error") or ""),
        "raw": res,
    }


def srun_logout(
    username: str,
    *,
    ip: str = "",
    ac_id: str = SRUN_AC_ID,
    base_url: str = SRUN_BASE_URL,
    timeout: float = 6.0,
    get_fn: Callable[[str, float], str] = _default_srun_get,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Log out the active Srun3000 captive portal session (normal logout + DM fallback)."""
    res = _jsonp_call(
        "/cgi-bin/srun_portal",
        {
            "action": "logout",
            "username": str(username or "").strip(),
            "ip": str(ip or "").strip(),
            "ac_id": str(ac_id),
        },
        base_url=base_url,
        timeout=timeout,
        get_fn=get_fn,
    )
    ok = str(res.get("error") or "").strip().lower() == "ok" or str(res.get("res") or "").strip().lower() == "ok"
    if ok:
        return {"ok": True, "raw": res}

    # Fallback: DM logout (if MacAuth is enabled on the controller)
    t_sec = str(int(time.time()))
    unbind = "1"
    clean_u = str(username or "").strip()
    clean_ip = str(ip or "").strip()
    sign = hashlib.sha1(f"{t_sec}{clean_u}{clean_ip}{unbind}{t_sec}".encode("utf-8")).hexdigest()
    dm_res = _jsonp_call(
        "/cgi-bin/rad_user_dm",
        {
            "ip": clean_ip,
            "username": clean_u,
            "time": t_sec,
            "unbind": unbind,
            "sign": sign,
        },
        base_url=base_url,
        timeout=timeout,
        get_fn=get_fn,
    )
    sleep_fn(0.2)
    dm_ok = str(dm_res.get("error") or "").strip().lower() == "ok"
    return {"ok": dm_ok, "raw": dm_res or res}


def _is_srun_auth_error(res: Dict[str, Any]) -> bool:
    ecode = str(res.get("ecode") or "").strip().upper()
    err = str(res.get("error") or "").strip().lower()
    msg = str(res.get("error_msg") or "").strip().lower()
    if ecode in ("E2531", "E2553", "E2901", "E2616"):
        return True
    return any(tok in err or tok in msg for tok in ("password", "account_locked", "user_not_found", "passerror"))


def srun_login(
    username: str,
    password: str,
    *,
    ip: str = "",
    ac_id: str = SRUN_AC_ID,
    base_url: str = SRUN_BASE_URL,
    timeout: float = 8.0,
    get_fn: Callable[[str, float], str] = _default_srun_get,
    platform: Optional[str] = None,
) -> Dict[str, Any]:
    """Authenticate against XMUM's Srun3000 portal (`/cgi-bin/get_challenge` + `/cgi-bin/srun_portal`)."""
    clean_user = str(username or "").strip()
    clean_pass = str(password or "")
    if not clean_user or not clean_pass:
        return {"ok": False, "auth_failed": True, "error": "Missing Wi-Fi credentials"}

    chal = _jsonp_call(
        "/cgi-bin/get_challenge",
        {"username": clean_user, "ip": str(ip or "").strip()},
        base_url=base_url,
        timeout=timeout,
        get_fn=get_fn,
    )
    token = str(chal.get("challenge") or "").strip()
    resolved_ip = str(ip or chal.get("client_ip") or chal.get("online_ip") or "").strip()
    if not token:
        err_msg = str(chal.get("error_msg") or chal.get("error") or "Could not obtain Srun challenge token")
        return {"ok": False, "ip": resolved_ip, "error": err_msg, "raw": chal}

    hmd5 = srun_hmd5(clean_pass, token)
    info = srun_encode_info(
        username=clean_user,
        password=clean_pass,
        ip=resolved_ip,
        token=token,
        ac_id=str(ac_id),
    )
    chksum = srun_chksum(
        token=token,
        username=clean_user,
        hmd5=hmd5,
        ac_id=str(ac_id),
        ip=resolved_ip,
        info=info,
    )

    plat = platform or sys.platform
    os_name = "Windows 10" if plat == "win32" else ("Mac OS" if plat == "darwin" else "Linux")
    dev_name = "Windows" if plat == "win32" else ("Macintosh" if plat == "darwin" else "Linux")

    res = _jsonp_call(
        "/cgi-bin/srun_portal",
        {
            "action": "login",
            "username": clean_user,
            "password": f"{{MD5}}{hmd5}",
            "os": os_name,
            "name": dev_name,
            "nas_ip": "",
            "double_stack": "0",
            "chksum": chksum,
            "info": info,
            "ac_id": str(ac_id),
            "ip": resolved_ip,
            "n": str(SRUN_N),
            "type": str(SRUN_TYPE),
        },
        base_url=base_url,
        timeout=timeout,
        get_fn=get_fn,
    )
    ecode = str(res.get("ecode") or "").strip().upper()
    err_str = str(res.get("error") or "").strip().lower()
    res_str = str(res.get("res") or "").strip().lower()
    suc_str = str(res.get("suc_msg") or "").strip().lower()
    err_msg_raw = str(res.get("error_msg") or res.get("ploy_msg") or "")
    already_online_conflict = (
        ecode == "E2620"
        or "ip_already_online_error" in suc_str
        or "ip_already_online_error" in err_str
        or "ip_already_online_error" in err_msg_raw.lower()
    )
    ok = (not already_online_conflict) and (err_str == "ok" or res_str == "ok" or suc_str == "login_ok")
    if ok:
        return {
            "ok": True,
            "username": str(res.get("username") or clean_user),
            "ip": str(res.get("client_ip") or resolved_ip),
            "raw": res,
        }
    err_msg = str(
        res.get("error_msg")
        or res.get("ploy_msg")
        or (res.get("suc_msg") if already_online_conflict else "")
        or res.get("error")
        or "Srun portal login failed"
    )
    return {
        "ok": False,
        "auth_failed": _is_srun_auth_error(res),
        "already_online_conflict": already_online_conflict,
        "ip": resolved_ip,
        "error": err_msg,
        "raw": res,
    }


def ensure_srun_portal_login(
    username: str,
    password: str,
    *,
    ip: str = "",
    force_reauth: bool = False,
    ac_id: str = SRUN_AC_ID,
    base_url: str = SRUN_BASE_URL,
    timeout: float = 8.0,
    get_fn: Callable[[str, float], str] = _default_srun_get,
    sleep_fn: Callable[[float], None] = time.sleep,
    platform: Optional[str] = None,
) -> Dict[str, Any]:
    """Ensure the Srun3000 portal on 'Student' Wi-Fi is logged in as `username`.

    - Already logged in as `username` (and `not force_reauth`): returns immediately.
    - Logged in as a different student (or `force_reauth=True`): logs out first, then logs in.
    - Not logged in (fresh captive portal): logs in automatically.
    """
    clean_user = str(username or "").strip()
    if not clean_user or not password:
        return {"ok": False, "error": "Missing credentials"}

    try:
        info = get_srun_user_info(ip=ip, base_url=base_url, timeout=min(timeout, 5.0), get_fn=get_fn)
    except Exception as exc:
        return {"ok": False, "portal_unreachable": True, "error": str(exc)}

    cur_ip = info.get("ip") or ip
    cur_user = str(info.get("username") or "").strip()
    already_online = bool(info.get("online"))

    if already_online and not force_reauth and cur_user.upper() == clean_user.upper():
        return {
            "ok": True,
            "already_online": True,
            "username": cur_user,
            "ip": cur_ip,
        }

    logged_out_prev = False
    need_switch = bool(
        already_online and (force_reauth or (cur_user and cur_user.upper() != clean_user.upper()))
    )

    # Probe srun_login BEFORE calling srun_logout: live srun.xmu.edu.my verifies LDAP credentials
    # first (returning E2901 on wrong password without dropping the active session, or
    # ip_already_online_error on valid credentials). Never knock a working Wi-Fi session offline
    # when the student's Wi-Fi/LDAP password differs from CAS.
    try:
        login_res = srun_login(
            clean_user,
            password,
            ip=cur_ip,
            ac_id=ac_id,
            base_url=base_url,
            timeout=timeout,
            get_fn=get_fn,
            platform=platform,
        )
    except Exception as exc:
        return {"ok": False, "portal_unreachable": True, "error": str(exc)}

    if login_res.get("auth_failed"):
        return login_res

    # If the gateway reports ip_already_online_error (or we are switching/reauthing an active session
    # and login did not succeed yet), log out the existing session once and complete login.
    if not login_res.get("ok") and (login_res.get("already_online_conflict") or need_switch):
        try:
            logout_res = srun_logout(
                cur_user or clean_user,
                ip=login_res.get("ip") or cur_ip,
                ac_id=ac_id,
                base_url=base_url,
                timeout=timeout,
                get_fn=get_fn,
                sleep_fn=sleep_fn,
            )
            logged_out_prev = bool(isinstance(logout_res, dict) and logout_res.get("ok"))
            sleep_fn(0.5)
            login_res = srun_login(
                clean_user,
                password,
                ip=login_res.get("ip") or cur_ip,
                ac_id=ac_id,
                base_url=base_url,
                timeout=timeout,
                get_fn=get_fn,
                platform=platform,
            )
            if login_res.get("ok"):
                logged_out_prev = True
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    if login_res.get("ok"):
        login_res["srun_authenticated"] = True
        login_res["reauthenticated"] = bool(logged_out_prev or need_switch)
    return login_res

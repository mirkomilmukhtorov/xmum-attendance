"""Local-only credential storage (Windows DPAPI on Win10/11; chmod 600 env file on macOS/Linux)."""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

KEYCHAIN_SERVICE = "xmum-attendance"
_KEYCHAIN_B64_PREFIX = "xmum-b64:"
_ACCT_RE = re.compile(r'"acct"<blob>="([^"]+)"')


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_protect(plaintext: str) -> str:
    raw = plaintext.encode("utf-8")
    blob_in = _DataBlob(len(raw), ctypes.create_string_buffer(raw, len(raw)))
    blob_out = _DataBlob()
    if not ctypes.windll.crypt32.CryptProtectData(  # type: ignore[attr-defined]
        ctypes.byref(blob_in), "XMUM-Attendance", None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise RuntimeError("Windows DPAPI CryptProtectData failed")
    try:
        protected = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return base64.b64encode(protected).decode("ascii")
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)  # type: ignore[attr-defined]


def _dpapi_unprotect(b64_cipher: str) -> str:
    raw = base64.b64decode(b64_cipher.encode("ascii"))
    blob_in = _DataBlob(len(raw), ctypes.create_string_buffer(raw, len(raw)))
    blob_out = _DataBlob()
    if not ctypes.windll.crypt32.CryptUnprotectData(  # type: ignore[attr-defined]
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise RuntimeError("Windows DPAPI CryptUnprotectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData).decode("utf-8")
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)  # type: ignore[attr-defined]


def default_windows_cred_path() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(base) / "XMUM-Attendance" / "credentials.json"


def default_posix_cred_path() -> Path:
    return Path.home() / ".xmum-attendance.env"


def _parse_env_file(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip()
            if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
                try:
                    v = json.loads(v) if v.startswith('"') else v[1:-1]
                except Exception:
                    v = v[1:-1]
            out[k] = v
    except Exception:
        pass
    return out


def _default_security_run(args: list[str], stdin_text: Optional[str] = None) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["security", *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=8,
    )
    return int(proc.returncode), proc.stdout or "", proc.stderr or ""


def _encode_keychain_secret(password: str) -> str:
    b64 = base64.b64encode(password.encode("utf-8")).decode("ascii")
    return f"{_KEYCHAIN_B64_PREFIX}{b64}"


def _decode_keychain_secret(raw: str) -> str:
    val = str(raw or "").rstrip("\r\n")
    if val.startswith(_KEYCHAIN_B64_PREFIX):
        payload = val[len(_KEYCHAIN_B64_PREFIX) :]
        return base64.b64decode(payload.encode("ascii")).decode("utf-8")
    return val


def _keychain_delete(
    service: str = KEYCHAIN_SERVICE,
    run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> None:
    runner = run_fn or _default_security_run
    for _ in range(5):
        rc, _, _ = runner(["delete-generic-password", "-s", service], None)
        if rc != 0:
            break


def _keychain_save(
    username: str,
    password: str,
    service: str = KEYCHAIN_SERVICE,
    run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> bool:
    runner = run_fn or _default_security_run
    _keychain_delete(service=service, run_fn=runner)
    encoded = _encode_keychain_secret(password)
    hex_secret = encoded.encode("utf-8").hex()
    stdin_cmd = f"add-generic-password -U -a {json.dumps(username)} -s {json.dumps(service)} -X {hex_secret}\n"
    rc, _, _ = runner(["-i"], stdin_cmd)
    if rc != 0:
        return False
    # `security -i` returns 0 even if an inner command fails; verify round-trip before returning True.
    ku, kp = _keychain_load(service=service, run_fn=runner)
    return ku == username.strip().upper() and kp == password


def _keychain_load(
    service: str = KEYCHAIN_SERVICE,
    run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> Tuple[str, str]:
    runner = run_fn or _default_security_run
    rc_meta, meta_out, _ = runner(["find-generic-password", "-s", service], None)
    if rc_meta != 0:
        return "", ""
    m = _ACCT_RE.search(meta_out or "")
    if not m:
        return "", ""
    username = m.group(1).strip().upper()
    rc_pw, pw_out, _ = runner(["find-generic-password", "-s", service, "-a", username, "-w"], None)
    if rc_pw != 0:
        return "", ""
    try:
        password = _decode_keychain_secret(pw_out)
    except Exception:
        return "", ""
    return (username, password) if (username and password) else ("", "")


def save_credentials(
    username: str,
    password: str,
    *,
    platform: Optional[str] = None,
    win_path: Optional[Path] = None,
    posix_path: Optional[Path] = None,
    use_keychain: Optional[bool] = None,
    security_run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> Path:
    plat = platform or sys.platform
    clean_u = str(username or "").strip().upper()
    clean_p = str(password or "").replace("\r", "").replace("\n", "")
    if not clean_u or not clean_p:
        raise ValueError("Student ID and password are required")

    if plat == "win32":
        target = win_path or default_windows_cred_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {"username": clean_u, "password_dpapi": _dpapi_protect(clean_p)}
        target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return target

    should_use_kc = (posix_path is None) if use_keychain is None else bool(use_keychain)
    if plat == "darwin" and should_use_kc:
        try:
            if _keychain_save(clean_u, clean_p, run_fn=security_run_fn):
                legacy = posix_path or default_posix_cred_path()
                try:
                    if legacy.is_file():
                        legacy.unlink()
                except Exception:
                    pass
                return Path(f"keychain://{KEYCHAIN_SERVICE}")
        except Exception:
            pass

    target = posix_path or default_posix_cred_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    content = (
        "# Local XMUM Attendance credentials (stored locally, chmod 600)\n"
        f"XMUM_USERNAME={clean_u}\n"
        f"XMUM_CAS_PASSWORD={json.dumps(clean_p)}\n"
    )
    target.write_text(content, encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except Exception:
        pass
    return target


def load_credentials(
    *,
    env: Optional[Dict[str, str]] = None,
    platform: Optional[str] = None,
    win_path: Optional[Path] = None,
    posix_path: Optional[Path] = None,
    use_keychain: Optional[bool] = None,
    security_run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> Tuple[str, str]:
    env_map = env if env is not None else os.environ
    env_u = str(env_map.get("XMUM_USERNAME") or "").strip().upper()
    env_p = str(env_map.get("XMUM_CAS_PASSWORD") or env_map.get("XMUM_PASSWORD") or "").strip()
    if env_u and env_p:
        return env_u, env_p

    plat = platform or sys.platform
    if plat == "win32":
        w_target = win_path or default_windows_cred_path()
        if w_target.is_file():
            try:
                data = json.loads(w_target.read_text(encoding="utf-8"))
                u = str(data.get("username") or "").strip().upper()
                p = _dpapi_unprotect(str(data.get("password_dpapi") or ""))
                if u and p:
                    return u, p
            except Exception:
                pass

    should_use_kc = (posix_path is None) if use_keychain is None else bool(use_keychain)
    if plat == "darwin" and should_use_kc:
        try:
            ku, kp = _keychain_load(run_fn=security_run_fn)
            if ku and kp:
                return ku, kp
        except Exception:
            pass

    p_target = posix_path or default_posix_cred_path()
    parsed = _parse_env_file(p_target)
    u = str(parsed.get("XMUM_USERNAME") or "").strip().upper()
    p = str(parsed.get("XMUM_CAS_PASSWORD") or parsed.get("XMUM_PASSWORD") or "").strip()
    if u and p:
        if plat == "darwin" and should_use_kc:
            try:
                if _keychain_save(u, p, run_fn=security_run_fn):
                    try:
                        if p_target.is_file():
                            p_target.unlink()
                    except Exception:
                        pass
            except Exception:
                pass
        return u, p

    return "", ""


def clear_credentials(
    *,
    platform: Optional[str] = None,
    win_path: Optional[Path] = None,
    posix_path: Optional[Path] = None,
    use_keychain: Optional[bool] = None,
    security_run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> None:
    plat = platform or sys.platform
    should_use_kc = (posix_path is None) if use_keychain is None else bool(use_keychain)
    if plat == "darwin" and should_use_kc:
        try:
            _keychain_delete(run_fn=security_run_fn)
        except Exception:
            pass
    targets = [posix_path or default_posix_cred_path()]
    if plat == "win32":
        targets.append(win_path or default_windows_cred_path())
    for t in targets:
        try:
            if t.exists():
                t.unlink()
        except Exception:
            pass


_DEFAULT_PREFS: Dict[str, Any] = {
    "refresh_wifi": True,
    "watch_enabled": False,
    "sync_room_ap": True,
}


def default_prefs_path(platform: Optional[str] = None) -> Path:
    plat = platform or sys.platform
    if plat == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "XMUM-Attendance" / "prefs.json"
    return Path.home() / ".xmum-attendance-prefs.json"


def load_prefs(prefs_path: Optional[Path] = None, platform: Optional[str] = None) -> Dict[str, Any]:
    out = dict(_DEFAULT_PREFS)
    target = prefs_path or default_prefs_path(platform=platform)
    if target.is_file():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                out.update(raw)
        except Exception:
            pass
    return out


def save_prefs(
    prefs: Dict[str, Any],
    prefs_path: Optional[Path] = None,
    platform: Optional[str] = None,
) -> Path:
    target = prefs_path or default_prefs_path(platform=platform)
    merged = dict(_DEFAULT_PREFS)
    merged.update(prefs or {})
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(merged, indent=2), encoding="utf-8")
    if (platform or sys.platform) != "win32":
        try:
            os.chmod(target, 0o600)
        except Exception:
            pass
    return target

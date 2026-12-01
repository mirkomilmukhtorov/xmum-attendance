"""Local-only credential storage (Windows DPAPI on Win10/11; chmod 600 env file on macOS/Linux)."""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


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


def save_credentials(
    username: str,
    password: str,
    *,
    platform: Optional[str] = None,
    win_path: Optional[Path] = None,
    posix_path: Optional[Path] = None,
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

    p_target = posix_path or default_posix_cred_path()
    parsed = _parse_env_file(p_target)
    u = str(parsed.get("XMUM_USERNAME") or "").strip().upper()
    p = str(parsed.get("XMUM_CAS_PASSWORD") or parsed.get("XMUM_PASSWORD") or "").strip()
    if u and p:
        return u, p

    return "", ""


def clear_credentials(
    *,
    platform: Optional[str] = None,
    win_path: Optional[Path] = None,
    posix_path: Optional[Path] = None,
) -> None:
    plat = platform or sys.platform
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

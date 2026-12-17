"""Shared stdlib-only platform, path, JSON, subprocess, and Wi-Fi BSSID primitives.

This module intentionally imports only the Python standard library so any module in
``xmum_attendance`` can depend on it without circular imports.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

_FORBIDDEN_MAC_BYTES = (b"\x00" * 6, b"\xff" * 6)


def app_data_path(
    win_name: str,
    posix_rel: str,
    *,
    platform: Optional[str] = None,
) -> Path:
    """Return standard per-user config/cache file path for Windows (%APPDATA%) or POSIX (~)."""
    plat = platform or sys.platform
    if plat == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "XMUM-Attendance" / win_name
    return Path.home() / posix_rel


def atomic_write_json(
    target: Path,
    data: Any,
    *,
    platform: Optional[str] = None,
    indent: Optional[int] = 2,
    ensure_ascii: bool = True,
    mode: int = 0o600,
) -> Path:
    """Atomically write JSON to ``target`` via temp file + chmod + os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=indent, ensure_ascii=ensure_ascii)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
        if (platform or sys.platform) != "win32":
            try:
                os.chmod(tmp_path, mode)
            except Exception:
                pass
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise
    return target


def clean_relaunch_env() -> Dict[str, str]:
    """Strip PyInstaller bootstrap vars so child EXEs extract cleanly after parent exits."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("_PYI_") and not k.startswith("_MEIPASS")
    }
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def run_cmd(
    cmd: List[str],
    *,
    timeout: int = 10,
    stdin_text: Optional[str] = None,
) -> tuple[int, str, str]:
    """Run a subprocess with CREATE_NO_WINDOW on Windows and UTF-8/locale-safe replacement decoding."""
    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "errors": "replace",
        "timeout": timeout,
    }
    if stdin_text is not None:
        kwargs["input"] = stdin_text
    if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.run(cmd, **kwargs)
    return int(proc.returncode), proc.stdout or "", proc.stderr or ""


def is_campus_ip(ip: Any) -> bool:
    return str(ip or "").strip().startswith("10.")


def is_campus_ssid(ssid: Any) -> bool:
    low = str(ssid or "").strip().lower()
    return low in ("student", "student-5g", "student 5g") or low.startswith(("student-", "student "))


def parse_bssid_bytes(bssid: Any) -> Optional[bytes]:
    """Parse a MAC/BSSID string into 6 raw bytes, or None if invalid/zero/broadcast."""
    text = str(bssid or "").strip()
    if not text or "redacted" in text.lower():
        return None
    hex_only = ""
    if ":" in text or "-" in text:
        parts = re.split(r"[:\-]", text)
        if len(parts) == 6 and all(re.fullmatch(r"[0-9a-fA-F]{1,2}", p) for p in parts):
            hex_only = "".join(p.zfill(2).lower() for p in parts)
    if not hex_only:
        hex_only = re.sub(r"[^0-9a-fA-F]", "", text).lower()
    if len(hex_only) != 12:
        return None
    raw = bytes.fromhex(hex_only)
    if raw in _FORBIDDEN_MAC_BYTES:
        return None
    return raw


def normalize_bssid(raw: Any) -> str:
    parsed = parse_bssid_bytes(raw)
    if parsed is None:
        return ""
    return ":".join(f"{b:02x}" for b in parsed)


def bssid_physical_ap_base(raw: Any) -> str:
    """Return the 32-MAC physical AP hardware block base (`last_byte & 0xE0`) for dual-band enterprise APs."""
    mac = normalize_bssid(raw)
    if not mac:
        return ""
    parts = mac.split(":")
    return f"{':'.join(parts[:5])}:{(int(parts[5], 16) & 0xE0):02x}"


def parse_macos_wifi_device(stdout: str) -> str:
    lines = str(stdout or "").splitlines()
    for i, line in enumerate(lines):
        if "Hardware Port: Wi-Fi" in line or "Hardware Port: AirPort" in line:
            for j in range(i + 1, min(i + 4, len(lines))):
                stripped = lines[j].strip()
                if stripped.lower().startswith("device:"):
                    return stripped.split(":", 1)[1].strip() or "en0"
    return "en0"


def parse_hhmm_minutes(hhmm: Any) -> Optional[int]:
    """Parse ``HH:MM`` or ``HH:MM:SS`` into minutes since midnight, or ``None`` if invalid."""
    parts = str(hhmm or "").strip().split(":")
    if len(parts) < 2:
        return None
    try:
        h = int(parts[0])
        m = int(parts[1][:2])
    except ValueError:
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h * 60 + m


def resource_path(rel_path: str) -> Path:
    """Resolve bundled asset paths in both PyInstaller builds and editable checkouts."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    cand = base / rel_path
    if cand.exists():
        return cand
    return Path(__file__).resolve().parent.parent / rel_path

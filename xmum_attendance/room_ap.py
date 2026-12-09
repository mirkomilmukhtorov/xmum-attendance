"""Local + optional Community VPS Room-AP BSSID helpers (anonymous roomName + MAC only)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import __version__
from .client import build_ssl_context
from .wifi import parse_macos_wifi_device

DEFAULT_REGISTRY_URL = "https://xmum-ap.149-118-48-80.sslip.io"

_ROOM_RE = re.compile(r"^[A-Z0-9#._/\- ]{2,40}$")
_HEX_MAC_RE = re.compile(r"^[0-9a-f]{12}$")
_FORBIDDEN_MACS = {"00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"}


def get_registry_url(override: Optional[str] = None, env: Optional[Dict[str, str]] = None) -> str:
    env_map = env if env is not None else os.environ
    raw = str(override or env_map.get("XMUM_AP_REGISTRY_URL") or DEFAULT_REGISTRY_URL).strip().rstrip("/")
    return raw or DEFAULT_REGISTRY_URL


def normalize_room_name(raw: Any) -> str:
    cleaned = re.sub(r"\s+", " ", str(raw or "").strip().upper())
    return cleaned if _ROOM_RE.match(cleaned) else ""


def normalize_bssid(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text or "redacted" in text.lower():
        return ""
    hex_only = re.sub(r"[^0-9a-fA-F]", "", text).lower()
    if not _HEX_MAC_RE.match(hex_only):
        return ""
    mac = ":".join(hex_only[i : i + 2] for i in range(0, 12, 2))
    if mac in _FORBIDDEN_MACS:
        return ""
    return mac


def parse_windows_wifi_interface(stdout: str) -> Dict[str, Any]:
    """Parse `netsh wlan show interfaces` output for SSID, AP BSSID, Band, and Signal %."""
    ssid = ""
    bssid = ""
    band = ""
    signal_pct: Optional[int] = None

    for line in str(stdout or "").splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        k = key.strip().lower()
        v = val.strip()
        if not v:
            continue
        if k in ("ap bssid", "bssid") and not bssid:
            bssid = normalize_bssid(v)
        elif k == "ssid" and not ssid:
            ssid = v
        elif k == "band" and not band:
            band = v
        elif k == "radio type" and not band:
            band = v
        elif k == "signal" and signal_pct is None:
            m = re.search(r"(\d+)\s*%", v)
            if m:
                signal_pct = max(0, min(100, int(m.group(1))))

    return {
        "ssid": ssid,
        "bssid": bssid,
        "band": band,
        "signal_pct": signal_pct,
        "redacted": False,
    }


def parse_macos_wifi_summary(stdout: str) -> Dict[str, Any]:
    """Parse `ipconfig getsummary <dev>` output; marks `redacted=True` when macOS hides BSSID."""
    ssid = ""
    bssid = ""
    redacted = False

    for line in str(stdout or "").splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        k = key.strip().lower()
        v = val.strip()
        if k == "bssid":
            if "redacted" in v.lower() or not v:
                redacted = True
            else:
                bssid = normalize_bssid(v)
        elif k == "ssid":
            if "redacted" not in v.lower():
                ssid = v

    if not bssid and not redacted:
        redacted = True

    return {
        "ssid": ssid,
        "bssid": bssid,
        "band": "",
        "signal_pct": None,
        "redacted": redacted and not bssid,
    }


def _default_run(cmd: List[str]) -> tuple[int, str, str]:
    kwargs: Dict[str, Any] = {"capture_output": True, "text": True, "timeout": 8}
    if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.run(cmd, **kwargs)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def get_current_wifi_info(
    *,
    platform: Optional[str] = None,
    run_fn: Callable[[List[str]], tuple[int, str, str]] = _default_run,
) -> Dict[str, Any]:
    """Read current Wi-Fi SSID/BSSID/signal from the OS without blocking or prompting."""
    plat = platform or sys.platform
    try:
        if plat == "win32":
            rc, out, _ = run_fn(["netsh", "wlan", "show", "interfaces"])
            if rc == 0:
                return parse_windows_wifi_interface(out)
        elif plat == "darwin":
            _, ports_out, _ = run_fn(["networksetup", "-listallhardwareports"])
            dev = parse_macos_wifi_device(ports_out)
            rc, sum_out, _ = run_fn(["ipconfig", "getsummary", dev])
            if rc == 0:
                return parse_macos_wifi_summary(sum_out)
    except Exception:
        pass
    return {"ssid": "", "bssid": "", "band": "", "signal_pct": None, "redacted": plat == "darwin"}


def default_ap_cache_path(platform: Optional[str] = None) -> Path:
    plat = platform or sys.platform
    if plat == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "XMUM-Attendance" / "room_aps.json"
    return Path.home() / ".xmum-attendance-room-aps.json"


def load_local_ap_cache(
    cache_path: Optional[Path] = None,
    *,
    platform: Optional[str] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    target = cache_path or default_ap_cache_path(platform=platform)
    if not target.is_file():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): list(v) for k, v in raw.items() if isinstance(v, list)}
    except Exception:
        pass
    return {}


def save_local_ap_cache(
    data: Dict[str, List[Dict[str, Any]]],
    cache_path: Optional[Path] = None,
    *,
    platform: Optional[str] = None,
) -> Path:
    target = cache_path or default_ap_cache_path(platform=platform)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, indent=2), encoding="utf-8")
    if (platform or sys.platform) != "win32":
        try:
            os.chmod(target, 0o600)
        except Exception:
            pass
    return target


def record_local_room_ap(
    room_name: str,
    bssid: str,
    *,
    ssid: str = "",
    band: str = "",
    signal_pct: Optional[int] = None,
    cache_path: Optional[Path] = None,
    platform: Optional[str] = None,
) -> bool:
    norm_room = normalize_room_name(room_name)
    norm_bssid = normalize_bssid(bssid)
    if not norm_room or not norm_bssid:
        return False

    cache = load_local_ap_cache(cache_path=cache_path, platform=platform)
    entries = cache.setdefault(norm_room, [])
    for entry in entries:
        if normalize_bssid(entry.get("bssid")) == norm_bssid:
            if ssid:
                entry["ssid"] = ssid
            if band:
                entry["band"] = band
            if signal_pct is not None:
                prev = entry.get("maxSignalPct")
                entry["maxSignalPct"] = max(prev, signal_pct) if isinstance(prev, int) else signal_pct
            entry["seenCount"] = int(entry.get("seenCount") or 1) + 1
            save_local_ap_cache(cache, cache_path=cache_path, platform=platform)
            return True

    entries.append(
        {
            "roomName": norm_room,
            "bssid": norm_bssid,
            "ssid": ssid,
            "band": band,
            "maxSignalPct": signal_pct,
            "seenCount": 1,
        }
    )
    save_local_ap_cache(cache, cache_path=cache_path, platform=platform)
    return True


def _default_http_get(url: str, timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": f"xmum-attendance/{__version__}", "Accept": "application/json"},
        method="GET",
    )
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=build_ssl_context()))
    with opener.open(req, timeout=timeout) as resp:
        return int(resp.status), resp.read()


def _default_http_post(url: str, payload: Dict[str, Any], timeout: float) -> tuple[int, bytes]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "User-Agent": f"xmum-attendance/{__version__}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=build_ssl_context()))
    with opener.open(req, timeout=timeout) as resp:
        return int(resp.status), resp.read()


def fetch_room_aps(
    room_name: str,
    *,
    registry_url: Optional[str] = None,
    fetch_fn: Optional[Callable[[str, float], Any]] = None,
    timeout: float = 3.5,
) -> List[Dict[str, Any]]:
    norm_room = normalize_room_name(room_name)
    if not norm_room:
        return []
    base = get_registry_url(registry_url)
    url = f"{base}/api/v1/rooms/{urllib.parse.quote(norm_room, safe='')}"
    getter = fetch_fn or _default_http_get
    try:
        res = getter(url, timeout)
        if isinstance(res, tuple):
            status, raw = res
            if int(status) != 200:
                return []
            data = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw))
        elif isinstance(res, dict):
            data = res
        else:
            return []
        aps = data.get("aps")
        return list(aps) if isinstance(aps, list) else []
    except Exception:
        return []


def report_verified_room_ap(
    room_name: str,
    wifi_info: Dict[str, Any],
    *,
    sync_enabled: bool = True,
    min_signal_pct: int = 55,
    registry_url: Optional[str] = None,
    cache_path: Optional[Path] = None,
    platform: Optional[str] = None,
    post_fn: Optional[Callable[[str, Dict[str, Any], float], Any]] = None,
    timeout: float = 3.5,
) -> Dict[str, Any]:
    """Record a verified classroom AP locally and (when enabled) sync anonymously to VPS."""
    norm_room = normalize_room_name(room_name)
    norm_bssid = normalize_bssid(wifi_info.get("bssid"))
    if not norm_room or not norm_bssid:
        reason = "redacted" if wifi_info.get("redacted") else "missing_bssid"
        return {"recorded_local": False, "synced": False, "reason": reason}

    sig = wifi_info.get("signal_pct")
    if isinstance(sig, int) and sig < min_signal_pct:
        return {"recorded_local": False, "synced": False, "reason": "weak_signal"}

    ssid = str(wifi_info.get("ssid") or "").strip()
    band = str(wifi_info.get("band") or "").strip()
    record_local_room_ap(
        norm_room,
        norm_bssid,
        ssid=ssid,
        band=band,
        signal_pct=sig,
        cache_path=cache_path,
        platform=platform,
    )

    if not sync_enabled:
        return {"recorded_local": True, "synced": False, "roomName": norm_room, "bssid": norm_bssid}

    base = get_registry_url(registry_url)
    payload: Dict[str, Any] = {
        "roomName": norm_room,
        "bssid": norm_bssid,
        "ssid": ssid,
        "band": band,
    }
    if sig is not None:
        payload["signalPct"] = sig

    poster = post_fn or _default_http_post
    try:
        res = poster(f"{base}/api/v1/rooms/report", payload, timeout)
        if isinstance(res, tuple):
            status, raw = res
            ok = int(status) == 200
            parsed = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)) if ok else {}
            return {
                "recorded_local": True,
                "synced": ok,
                "roomName": norm_room,
                "bssid": norm_bssid,
                "seenCount": parsed.get("seenCount"),
            }
    except Exception:
        pass
    return {"recorded_local": True, "synced": False, "roomName": norm_room, "bssid": norm_bssid}


def check_room_ap_match(
    room_name: str,
    wifi_info: Optional[Dict[str, Any]] = None,
    *,
    sync_enabled: bool = True,
    registry_url: Optional[str] = None,
    cache_path: Optional[Path] = None,
    platform: Optional[str] = None,
    fetch_fn: Optional[Callable[[str, float], Any]] = None,
    run_fn: Optional[Callable[[List[str]], tuple[int, str, str]]] = None,
) -> Dict[str, Any]:
    """Check whether current Wi-Fi AP BSSID matches locally cached or community room APs."""
    norm_room = normalize_room_name(room_name)
    info = wifi_info if wifi_info is not None else get_current_wifi_info(
        platform=platform,
        run_fn=run_fn or _default_run,
    )
    current_bssid = normalize_bssid(info.get("bssid"))
    if not current_bssid:
        if info.get("redacted"):
            return {
                "status": "redacted",
                "message": "macOS hides AP BSSID (use Refresh Wi-Fi before check-in)",
            }
        return {"status": "unknown", "message": "Current Wi-Fi BSSID unavailable"}

    known: set[str] = set()
    local_cache = load_local_ap_cache(cache_path=cache_path, platform=platform)
    for item in local_cache.get(norm_room, []):
        mac = normalize_bssid(item.get("bssid"))
        if mac:
            known.add(mac)

    if current_bssid in known:
        return {
            "status": "matched",
            "bssid": current_bssid,
            "message": f"Classroom AP matched ({norm_room})",
        }

    if sync_enabled and norm_room:
        remote_aps = fetch_room_aps(norm_room, registry_url=registry_url, fetch_fn=fetch_fn)
        cache_dirty = False
        entries = local_cache.setdefault(norm_room, [])
        existing_by_mac = {
            normalize_bssid(e.get("bssid")): e
            for e in entries
            if normalize_bssid(e.get("bssid"))
        }
        for item in remote_aps:
            mac = normalize_bssid(item.get("bssid"))
            if not mac:
                continue
            known.add(mac)
            if mac not in existing_by_mac:
                new_entry = {
                    "roomName": norm_room,
                    "bssid": mac,
                    "ssid": str(item.get("ssid") or "").strip(),
                    "band": str(item.get("band") or "").strip(),
                    "maxSignalPct": item.get("maxSignalPct"),
                    "seenCount": int(item.get("seenCount") or 1),
                }
                entries.append(new_entry)
                existing_by_mac[mac] = new_entry
                cache_dirty = True
        if cache_dirty:
            try:
                save_local_ap_cache(local_cache, cache_path=cache_path, platform=platform)
            except Exception:
                pass

    if not known:
        label = norm_room or "this room"
        return {"status": "unknown", "bssid": current_bssid, "message": f"No AP mapped for {label} yet"}

    if current_bssid in known:
        return {
            "status": "matched",
            "bssid": current_bssid,
            "message": f"Classroom AP matched ({norm_room})",
        }

    return {
        "status": "different_ap",
        "bssid": current_bssid,
        "message": "Different AP detected — refresh Wi-Fi once seated",
    }

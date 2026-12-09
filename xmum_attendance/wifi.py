"""Cross-platform Campus Wi-Fi detection and auto-switching (Windows 10/11 & macOS)."""
from __future__ import annotations

import ctypes
import os
import re
import socket
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

DEFAULT_STUDENT_SSIDS = ["Student-5G", "student 5g", "Student", "student"]
CAMPUS_HOST = "acad.xmu.edu.my"
_FORBIDDEN_MAC_BYTES = (b"\x00" * 6, b"\xff" * 6)
_MIN_TARGET_RSSI_DBM = -120
_MIN_TARGET_SIGNAL_PCT = 1
_WEAK_SIGNAL_RSSI_DBM = -85
_WEAK_SIGNAL_PCT = 24
_WEAK_TARGET_TIMEOUT_SEC = 8.0


def _is_weak_ap_signal(ap: Dict[str, Any]) -> bool:
    rssi_raw = ap.get("rssi_dbm")
    if isinstance(rssi_raw, (int, float)) and -120 <= float(rssi_raw) < 0:
        return float(rssi_raw) < float(_WEAK_SIGNAL_RSSI_DBM)
    sig_raw = ap.get("signal_pct")
    if isinstance(sig_raw, (int, float)) and 0 <= float(sig_raw) <= 100:
        return float(sig_raw) < float(_WEAK_SIGNAL_PCT)
    return False


def is_campus_ip(ip: str) -> bool:
    return str(ip or "").strip().startswith("10.")


def parse_bssid_bytes(bssid: Any) -> Optional[bytes]:
    """Parse a MAC/BSSID string into 6 raw bytes, or None if invalid/zero/broadcast."""
    text = str(bssid or "").strip()
    if not text or "redacted" in text.lower():
        return None
    hex_only = re.sub(r"[^0-9a-fA-F]", "", text).lower()
    if len(hex_only) != 12:
        return None
    raw = bytes.fromhex(hex_only)
    if raw in _FORBIDDEN_MAC_BYTES:
        return None
    return raw


def normalize_bssid_str(bssid: Any) -> str:
    raw = parse_bssid_bytes(bssid)
    if raw is None:
        return ""
    return ":".join(f"{b:02x}" for b in raw)


def parse_windows_bssid_scan(
    stdout: str,
    candidates: Sequence[str] = DEFAULT_STUDENT_SSIDS,
) -> List[Dict[str, Any]]:
    """Parse `netsh wlan show networks mode=bssid` output across Windows locales."""
    cand_lower = {str(s or "").strip().lower() for s in candidates if str(s or "").strip()}
    results: List[Dict[str, Any]] = []
    current_ssid = ""
    current_entry: Optional[Dict[str, Any]] = None

    for raw_line in str(stdout or "").splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        left, right = line.split(":", 1)
        key = left.strip().lower()
        val = right.strip()

        if re.match(r"^ssid\s+\d+$", key):
            current_ssid = val
            current_entry = None
            continue

        if re.match(r"^bssid\s+\d+$", key):
            mac = normalize_bssid_str(val)
            if mac and current_ssid and (not cand_lower or current_ssid.lower() in cand_lower):
                current_entry = {
                    "ssid": current_ssid,
                    "bssid": mac,
                    "signal_pct": None,
                }
                results.append(current_entry)
            else:
                current_entry = None
            continue

        if current_entry is not None and current_entry["signal_pct"] is None:
            m = re.match(r"^(\d{1,3})\s*%$", val)
            if m:
                current_entry["signal_pct"] = max(0, min(100, int(m.group(1))))

    return results


def select_best_visible_room_ap(
    visible_aps: Sequence[Dict[str, Any]],
    target_bssids: Sequence[str],
    *,
    candidates: Sequence[str] = DEFAULT_STUDENT_SSIDS,
    min_rssi_dbm: int = _MIN_TARGET_RSSI_DBM,
    min_signal_pct: int = _MIN_TARGET_SIGNAL_PCT,
) -> List[Dict[str, Any]]:
    """Return visible campus APs matching target classroom BSSIDs, ordered strongest-first."""
    target_set = {m for m in (normalize_bssid_str(b) for b in (target_bssids or [])) if m}
    if not target_set:
        return []

    cand_list = [str(s or "").strip().lower() for s in (candidates or []) if str(s or "").strip()]
    cand_set = set(cand_list)
    best_by_key: Dict[tuple[str, str], tuple[float, int, Dict[str, Any]]] = {}

    for item in visible_aps or []:
        mac = normalize_bssid_str(item.get("bssid"))
        if not mac or mac not in target_set:
            continue
        ssid = str(item.get("ssid") or "").strip()
        ssid_low = ssid.lower()
        if cand_set and ssid_low not in cand_set:
            continue

        rssi_raw = item.get("rssi_dbm")
        sig_raw = item.get("signal_pct")
        eff_dbm: float
        if isinstance(rssi_raw, (int, float)) and -120 <= float(rssi_raw) < 0:
            if float(rssi_raw) < float(min_rssi_dbm):
                continue
            eff_dbm = float(rssi_raw)
        elif isinstance(sig_raw, (int, float)) and 0 <= float(sig_raw) <= 100:
            if float(sig_raw) < float(min_signal_pct):
                continue
            eff_dbm = -100.0 + (float(sig_raw) / 2.0)
        else:
            eff_dbm = -90.0

        ssid_rank = cand_list.index(ssid_low) if ssid_low in cand_list else len(cand_list)
        # Small +3 dB preference for 5 GHz SSID on near-ties, while stronger 2.4 GHz wall penetration still wins
        score = eff_dbm + (3.0 if "5g" in ssid_low else 0.0)
        key = (ssid_low, mac)
        normalized_item = dict(item, ssid=ssid, bssid=mac)
        prev = best_by_key.get(key)
        if prev is None or (score, -ssid_rank) > (prev[0], -prev[1]):
            best_by_key[key] = (score, ssid_rank, normalized_item)

    ranked = sorted(best_by_key.values(), key=lambda t: (-t[0], t[1], t[2]["bssid"]))
    return [t[2] for t in ranked]


def build_windows_bssid_list(bssids: Sequence[str]) -> Optional[ctypes.Structure]:
    """Build a Win32 DOT11_BSSID_LIST structure for WlanConnect pDesiredBssidList."""
    raw_macs = [b for b in (parse_bssid_bytes(m) for m in (bssids or [])) if b is not None]
    if not raw_macs:
        return None
    count = len(raw_macs)

    class _NdisObjectHeader(ctypes.Structure):
        _fields_ = [
            ("Type", ctypes.c_ubyte),
            ("Revision", ctypes.c_ubyte),
            ("Size", ctypes.c_uint16),
        ]

    class _Dot11BssidList(ctypes.Structure):
        _fields_ = [
            ("Header", _NdisObjectHeader),
            ("uNumOfEntries", ctypes.c_uint32),
            ("uTotalNumOfEntries", ctypes.c_uint32),
            ("BSSIDs", (ctypes.c_ubyte * 6) * count),
        ]

    obj = _Dot11BssidList()
    obj.Header.Type = 0x80  # NDIS_OBJECT_TYPE_DEFAULT
    obj.Header.Revision = 1  # DOT11_BSSID_LIST_REVISION_1
    obj.Header.Size = ctypes.sizeof(_Dot11BssidList)
    obj.uNumOfEntries = count
    obj.uTotalNumOfEntries = count
    for idx, mac in enumerate(raw_macs):
        for b_idx, byte_val in enumerate(mac):
            obj.BSSIDs[idx][b_idx] = byte_val
    return obj


class _WinGuid(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _WlanInterfaceInfo(ctypes.Structure):
    _fields_ = [
        ("InterfaceGuid", _WinGuid),
        ("strInterfaceDescription", ctypes.c_wchar * 256),
        ("isState", ctypes.c_uint32),
    ]


class _WlanInterfaceInfoList(ctypes.Structure):
    _fields_ = [
        ("dwNumberOfItems", ctypes.c_uint32),
        ("dwIndex", ctypes.c_uint32),
        ("InterfaceInfo", _WlanInterfaceInfo * 1),
    ]


class _WlanConnectionParameters(ctypes.Structure):
    _fields_ = [
        ("wlanConnectionMode", ctypes.c_uint32),
        ("strProfile", ctypes.c_wchar_p),
        ("pDot11Ssid", ctypes.c_void_p),
        ("pDesiredBssidList", ctypes.c_void_p),
        ("dot11BssType", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
    ]


def _wlanapi_trigger_scan(*, sleep_fn: Callable[[float], None] = time.sleep) -> bool:
    """Ask Windows WLAN AutoConfig for a fresh active BSSID scan when the cache misses the room AP."""
    if sys.platform != "win32":
        return False
    handle = ctypes.c_void_p(0)
    iface_list_ptr = ctypes.c_void_p(0)
    wlanapi: Any = None
    try:
        wlanapi = ctypes.WinDLL("wlanapi")  # type: ignore[attr-defined]
        wlanapi.WlanOpenHandle.argtypes = [
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        wlanapi.WlanOpenHandle.restype = ctypes.c_uint32
        wlanapi.WlanEnumInterfaces.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        wlanapi.WlanEnumInterfaces.restype = ctypes.c_uint32
        wlanapi.WlanScan.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_WinGuid),
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        wlanapi.WlanScan.restype = ctypes.c_uint32
        wlanapi.WlanFreeMemory.argtypes = [ctypes.c_void_p]
        wlanapi.WlanFreeMemory.restype = None
        wlanapi.WlanCloseHandle.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        wlanapi.WlanCloseHandle.restype = ctypes.c_uint32

        negotiated = ctypes.c_uint32(0)
        rc = int(wlanapi.WlanOpenHandle(2, None, ctypes.byref(negotiated), ctypes.byref(handle)))
        if rc != 0 or not handle.value:
            return False
        rc = int(wlanapi.WlanEnumInterfaces(handle, None, ctypes.byref(iface_list_ptr)))
        if rc != 0 or not iface_list_ptr.value:
            return False
        iface_list = ctypes.cast(iface_list_ptr, ctypes.POINTER(_WlanInterfaceInfoList)).contents
        num_ifaces = int(iface_list.dwNumberOfItems)
        if num_ifaces <= 0:
            return False
        arr_ptr = ctypes.cast(ctypes.addressof(iface_list.InterfaceInfo), ctypes.POINTER(_WlanInterfaceInfo))
        chosen_guid = arr_ptr[0].InterfaceGuid
        for i in range(num_ifaces):
            if int(arr_ptr[i].isState) == 1:
                chosen_guid = arr_ptr[i].InterfaceGuid
                break
        rc = int(wlanapi.WlanScan(handle, ctypes.byref(chosen_guid), None, None, None))
        if rc != 0:
            return False
        sleep_fn(1.8)
        return True
    except Exception:
        return False
    finally:
        if wlanapi is not None:
            if iface_list_ptr.value:
                try:
                    wlanapi.WlanFreeMemory(iface_list_ptr)
                except Exception:
                    pass
            if handle.value:
                try:
                    wlanapi.WlanCloseHandle(handle, None)
                except Exception:
                    pass


def _wlanapi_connect_bssid(
    profile_name: str,
    bssid: str,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    """Associate Windows Wi-Fi directly to a specific BSSID using a saved profile via wlanapi.dll."""
    if sys.platform != "win32":
        return False, "not_windows"
    bssid_list = build_windows_bssid_list([bssid])
    if bssid_list is None or not str(profile_name or "").strip():
        return False, "invalid_args"

    handle = ctypes.c_void_p(0)
    iface_list_ptr = ctypes.c_void_p(0)
    wlanapi: Any = None
    try:
        wlanapi = ctypes.WinDLL("wlanapi")  # type: ignore[attr-defined]
        wlanapi.WlanOpenHandle.argtypes = [
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        wlanapi.WlanOpenHandle.restype = ctypes.c_uint32
        wlanapi.WlanEnumInterfaces.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        wlanapi.WlanEnumInterfaces.restype = ctypes.c_uint32
        wlanapi.WlanDisconnect.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_WinGuid),
            ctypes.c_void_p,
        ]
        wlanapi.WlanDisconnect.restype = ctypes.c_uint32
        wlanapi.WlanConnect.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_WinGuid),
            ctypes.POINTER(_WlanConnectionParameters),
            ctypes.c_void_p,
        ]
        wlanapi.WlanConnect.restype = ctypes.c_uint32
        wlanapi.WlanFreeMemory.argtypes = [ctypes.c_void_p]
        wlanapi.WlanFreeMemory.restype = None
        wlanapi.WlanCloseHandle.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        wlanapi.WlanCloseHandle.restype = ctypes.c_uint32

        negotiated = ctypes.c_uint32(0)
        rc = int(wlanapi.WlanOpenHandle(2, None, ctypes.byref(negotiated), ctypes.byref(handle)))
        if rc != 0 or not handle.value:
            return False, f"WlanOpenHandle error {rc}"

        rc = int(wlanapi.WlanEnumInterfaces(handle, None, ctypes.byref(iface_list_ptr)))
        if rc != 0 or not iface_list_ptr.value:
            return False, f"WlanEnumInterfaces error {rc}"

        iface_list = ctypes.cast(iface_list_ptr, ctypes.POINTER(_WlanInterfaceInfoList)).contents
        num_ifaces = int(iface_list.dwNumberOfItems)
        if num_ifaces <= 0:
            return False, "No Wi-Fi interface found"

        arr_ptr = ctypes.cast(ctypes.addressof(iface_list.InterfaceInfo), ctypes.POINTER(_WlanInterfaceInfo))
        chosen_guid = arr_ptr[0].InterfaceGuid
        for i in range(num_ifaces):
            if int(arr_ptr[i].isState) == 1:  # wlan_interface_state_connected
                chosen_guid = arr_ptr[i].InterfaceGuid
                break

        # Drop sticky corridor BSSID so the driver honors pDesiredBssidList cleanly
        wlanapi.WlanDisconnect(handle, ctypes.byref(chosen_guid), None)
        sleep_fn(0.5)

        params = _WlanConnectionParameters()
        params.wlanConnectionMode = 0  # wlan_connection_mode_profile
        params.strProfile = str(profile_name)
        params.pDot11Ssid = None
        params.pDesiredBssidList = ctypes.addressof(bssid_list)
        params.dot11BssType = 1  # dot11_BSS_type_infrastructure
        params.dwFlags = 0

        rc = int(wlanapi.WlanConnect(handle, ctypes.byref(chosen_guid), ctypes.byref(params), None))
        if rc != 0:
            return False, f"WlanConnect error {rc}"
        return True, ""
    except Exception as exc:
        return False, str(exc)
    finally:
        if wlanapi is not None:
            if iface_list_ptr.value:
                try:
                    wlanapi.WlanFreeMemory(iface_list_ptr)
                except Exception:
                    pass
            if handle.value:
                try:
                    wlanapi.WlanCloseHandle(handle, None)
                except Exception:
                    pass


def select_student_ssid(
    preferred_networks: Sequence[str],
    candidates: Sequence[str] = DEFAULT_STUDENT_SSIDS,
) -> str:
    """Pick exact Student Wi-Fi SSID from saved profiles (never matching Student@APU)."""
    saved = [str(s or "").strip() for s in preferred_networks if str(s or "").strip()]
    cands = [str(s or "").strip() for s in candidates if str(s or "").strip()]
    for cand in cands:
        if cand in saved:
            return cand
    for cand in cands:
        lower = cand.lower()
        for item in saved:
            if item.lower() == lower:
                return item
    return "Student" if "Student" in cands else (cands[-1] if cands else "Student")


def parse_macos_wifi_device(stdout: str) -> str:
    lines = str(stdout or "").splitlines()
    for i, line in enumerate(lines):
        if "Hardware Port: Wi-Fi" in line or "Hardware Port: AirPort" in line:
            for j in range(i + 1, min(i + 4, len(lines))):
                stripped = lines[j].strip()
                if stripped.lower().startswith("device:"):
                    return stripped.split(":", 1)[1].strip() or "en0"
    return "en0"


def parse_macos_preferred(stdout: str) -> List[str]:
    return [line.strip() for line in str(stdout or "").splitlines()[1:] if line.strip()]


def parse_windows_profiles(stdout: str) -> List[str]:
    """Parse `netsh wlan show profiles` output across all Windows 10/11 system locales."""
    profiles: List[str] = []
    for line in str(stdout or "").splitlines():
        if ":" in line:
            left, right = line.split(":", 1)
            val = right.strip()
            # Profile lines have non-empty text after ':' and an indented/keyword label on the left
            if val and left.strip():
                profiles.append(val)
    return profiles


def _default_lookup(host: str) -> str:
    try:
        return socket.gethostbyname(host)
    except Exception:
        return ""


def _default_run(cmd: List[str]) -> tuple[int, str, str]:
    kwargs: Dict[str, Any] = {"capture_output": True, "text": True, "timeout": 15}
    if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.run(cmd, **kwargs)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _macos_iface_ip(
    dev: str,
    run_fn: Callable[[List[str]], tuple[int, str, str]],
) -> Optional[str]:
    """Return IPv4 on macOS Wi-Fi interface, '' if unassigned, or None if mocked/unavailable."""
    rc, out, _ = run_fn(["ipconfig", "getifaddr", dev])
    ip = str(out or "").strip()
    if ip:
        return ip
    if rc != 0:
        return ""
    return None


def _wait_for_campus_network(
    *,
    timeout: float,
    lookup_fn: Callable[[str], str],
    sleep_fn: Callable[[float], None],
    iface_ip_fn: Optional[Callable[[], Optional[str]]] = None,
    poll_interval: float = 0.8,
) -> tuple[bool, str, bool]:
    """Poll until campus DNS (and interface IP, when observable) reports 10.x.x.x.

    Returns ``(on_campus, last_lookup_ip, wrong_non_campus_iface)``.
    """
    budget = max(1.0, float(timeout))
    deadline = time.monotonic() + budget
    max_iters = max(2, int(budget / max(0.2, poll_interval)) + 2)
    last_ip = ""

    for _ in range(max_iters):
        iface_ip = iface_ip_fn() if iface_ip_fn is not None else None
        if iface_ip == "":
            # Interface has no DHCP IP yet; skip DNS lookup so stale cache cannot mislead.
            pass
        elif iface_ip is not None and not is_campus_ip(iface_ip):
            return False, last_ip, True
        else:
            last_ip = lookup_fn(CAMPUS_HOST)
            if is_campus_ip(last_ip):
                return True, last_ip, False

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sleep_fn(min(poll_interval, remaining))

    return False, last_ip, False


def _connect_windows_bssid(
    *,
    target_bssids: Sequence[str],
    saved_profiles: Sequence[str],
    candidates: Sequence[str],
    timeout: float,
    lookup_fn: Callable[[str], str],
    run_fn: Callable[[List[str]], tuple[int, str, str]],
    sleep_fn: Callable[[float], None],
    wlan_connect_fn: Optional[Callable[..., tuple[bool, str]]] = None,
    wlan_scan_fn: Optional[Callable[..., bool]] = None,
) -> Dict[str, Any]:
    """Scan visible campus APs on Windows and lock directly onto the strongest matching classroom BSSID."""
    saved_by_lower = {
        str(p or "").strip().lower(): str(p or "").strip()
        for p in (saved_profiles or [])
        if str(p or "").strip()
    }

    def _scan_matches() -> List[Dict[str, Any]]:
        rc, scan_out, _ = run_fn(["netsh", "wlan", "show", "networks", "mode=bssid"])
        if rc != 0 or not str(scan_out or "").strip():
            return []
        visible = parse_windows_bssid_scan(scan_out, candidates=candidates)
        if saved_by_lower:
            visible = [ap for ap in visible if str(ap.get("ssid") or "").strip().lower() in saved_by_lower]
        return select_best_visible_room_ap(visible, target_bssids, candidates=candidates)

    matches = _scan_matches()
    if not matches:
        scanner = wlan_scan_fn
        if scanner is None and sys.platform == "win32" and run_fn is _default_run and wlan_connect_fn is None:
            scanner = _wlanapi_trigger_scan
        if scanner is not None and scanner(sleep_fn=sleep_fn):
            matches = _scan_matches()
    if not matches:
        return {"targeted": False, "reason": "no_room_ap_visible"}

    connector = wlan_connect_fn
    if connector is None:
        if sys.platform != "win32" or run_fn is not _default_run:
            return {"targeted": False, "reason": "wlanapi_unavailable"}
        connector = _wlanapi_connect_bssid

    best = matches[0]
    profile_name = saved_by_lower.get(best["ssid"].lower(), best["ssid"])
    ok_call, err = connector(profile_name, best["bssid"], sleep_fn=sleep_fn)
    if not ok_call:
        return {
            "targeted": False,
            "reason": "wlan_connect_failed",
            "ssid": profile_name,
            "targeted_bssid": best["bssid"],
            "error": err,
        }

    wait_timeout = (
        min(float(timeout), _WEAK_TARGET_TIMEOUT_SEC)
        if _is_weak_ap_signal(best)
        else float(timeout)
    )
    on_campus, last_ip, _ = _wait_for_campus_network(
        timeout=wait_timeout,
        lookup_fn=lookup_fn,
        sleep_fn=sleep_fn,
        iface_ip_fn=None,
    )
    if on_campus:
        return {
            "targeted": True,
            "switched": True,
            "refreshed": True,
            "targeted_bssid": best["bssid"],
            "ssid": profile_name,
            "signal_pct": best.get("signal_pct"),
            "on_campus": True,
            "address": last_ip,
        }
    return {
        "targeted": False,
        "reason": "timeout",
        "ssid": profile_name,
        "targeted_bssid": best["bssid"],
        "address": last_ip,
    }


def _connect_macos_bssid(
    *,
    target_bssids: Sequence[str],
    candidates: Sequence[str],
    wifi_username: str,
    wifi_password: str,
    timeout: float,
    lookup_fn: Callable[[str], str],
    sleep_fn: Callable[[float], None],
    iface_ip_fn: Optional[Callable[[], Optional[str]]],
    run_fn: Callable[[List[str]], tuple[int, str, str]] = _default_run,
) -> Dict[str, Any]:
    """Scan visible campus APs on macOS CoreWLAN and associate directly to the classroom BSSID."""
    if sys.platform != "darwin" or run_fn is not _default_run:
        return {"targeted": False, "reason": "corewlan_unavailable"}
    user_str = str(wifi_username or "").strip()
    pass_str = str(wifi_password or "")
    if not user_str or not pass_str:
        return {"targeted": False, "reason": "missing_credentials"}

    target_set = {m for m in (normalize_bssid_str(b) for b in (target_bssids or [])) if m}
    if not target_set:
        return {"targeted": False, "reason": "no_targets"}

    try:
        objc = ctypes.cdll.LoadLibrary("/usr/lib/libobjc.A.dylib")
        ctypes.cdll.LoadLibrary("/System/Library/Frameworks/Foundation.framework/Foundation")
        ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreWLAN.framework/CoreWLAN")
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]

        # Use CFUNCTYPE so Python releases the GIL during blocking CoreWLAN scans/associations
        msg_obj = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_void = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_bool = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_ulong = ctypes.CFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_long = ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_cstr = ctypes.CFUNCTYPE(ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_idx = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(("objc_msgSend", objc))
        msg_nsstr = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p)(("objc_msgSend", objc))
        msg_scan = ctypes.CFUNCTYPE(
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )(("objc_msgSend", objc))
        msg_assoc = ctypes.CFUNCTYPE(
            ctypes.c_bool,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )(("objc_msgSend", objc))

        sel_utf8 = objc.sel_registerName(b"UTF8String")

        def _nsstr(ptr: Any) -> str:
            if not ptr:
                return ""
            raw = msg_cstr(ptr, sel_utf8)
            return raw.decode("utf-8", errors="ignore").strip() if raw else ""

        cls_pool = objc.objc_getClass(b"NSAutoreleasePool")
        pool = msg_obj(msg_obj(cls_pool, objc.sel_registerName(b"alloc")), objc.sel_registerName(b"init")) if cls_pool else None
        try:
            cls_client = objc.objc_getClass(b"CWWiFiClient")
            if not cls_client:
                return {"targeted": False, "reason": "corewlan_unavailable"}
            client = msg_obj(cls_client, objc.sel_registerName(b"sharedWiFiClient"))
            iface = msg_obj(client, objc.sel_registerName(b"interface")) if client else None
            if not iface:
                return {"targeted": False, "reason": "no_interface"}
            if not msg_bool(iface, objc.sel_registerName(b"powerOn")):
                return {"targeted": False, "reason": "wifi_power_off"}

            scan_err = ctypes.c_void_p(0)
            nets = msg_scan(iface, objc.sel_registerName(b"scanForNetworksWithName:error:"), None, ctypes.byref(scan_err))
            if not nets:
                return {"targeted": False, "reason": "scan_failed"}

            arr = msg_obj(nets, objc.sel_registerName(b"allObjects"))
            count = int(msg_ulong(arr, objc.sel_registerName(b"count"))) if arr else 0
            if count <= 0:
                return {"targeted": False, "reason": "no_networks"}

            sel_obj_at = objc.sel_registerName(b"objectAtIndex:")
            sel_ssid = objc.sel_registerName(b"ssid")
            sel_bssid = objc.sel_registerName(b"bssid")
            sel_rssi = objc.sel_registerName(b"rssiValue")

            visible_aps: List[Dict[str, Any]] = []
            saw_any_bssid = False
            for i in range(count):
                net_ptr = msg_idx(arr, sel_obj_at, i)
                if not net_ptr:
                    continue
                ssid = _nsstr(msg_obj(net_ptr, sel_ssid))
                bssid = normalize_bssid_str(_nsstr(msg_obj(net_ptr, sel_bssid)))
                if bssid:
                    saw_any_bssid = True
                rssi = int(msg_long(net_ptr, sel_rssi))
                visible_aps.append(
                    {
                        "ssid": ssid,
                        "bssid": bssid,
                        "rssi_dbm": rssi if -120 <= rssi < 0 else None,
                        "_network_ptr": net_ptr,
                    }
                )

            if not saw_any_bssid:
                return {"targeted": False, "reason": "bssid_redacted"}

            matches = select_best_visible_room_ap(visible_aps, list(target_set), candidates=candidates)
            if not matches:
                return {"targeted": False, "reason": "no_room_ap_visible"}

            best = matches[0]
            cls_nsstring = objc.objc_getClass(b"NSString")
            sel_from_utf8 = objc.sel_registerName(b"stringWithUTF8String:")
            ns_user = msg_nsstr(cls_nsstring, sel_from_utf8, user_str.encode("utf-8"))
            ns_pass = msg_nsstr(cls_nsstring, sel_from_utf8, pass_str.encode("utf-8"))
            if not ns_user or not ns_pass:
                return {"targeted": False, "reason": "nsstring_failed"}

            # Disassociate first so airportd does not short-circuit on the current corridor BSSID
            msg_void(iface, objc.sel_registerName(b"disassociate"))
            sleep_fn(0.4)

            assoc_err = ctypes.c_void_p(0)
            ok_assoc = bool(
                msg_assoc(
                    iface,
                    objc.sel_registerName(b"associateToEnterpriseNetwork:identity:username:password:error:"),
                    best["_network_ptr"],
                    None,
                    ns_user,
                    ns_pass,
                    ctypes.byref(assoc_err),
                )
            )
            if not ok_assoc:
                err_desc = ""
                if assoc_err.value:
                    err_desc = _nsstr(msg_obj(assoc_err.value, objc.sel_registerName(b"localizedDescription")))
                return {
                    "targeted": False,
                    "reason": "associate_failed",
                    "ssid": best["ssid"],
                    "targeted_bssid": best["bssid"],
                    "error": err_desc,
                }

            max_wait = _WEAK_TARGET_TIMEOUT_SEC if _is_weak_ap_signal(best) else 14.0
            on_campus, last_ip, _ = _wait_for_campus_network(
                timeout=min(max_wait, max(4.0, float(timeout))),
                lookup_fn=lookup_fn,
                sleep_fn=sleep_fn,
                iface_ip_fn=iface_ip_fn,
            )
            if on_campus:
                actual_bssid = normalize_bssid_str(_nsstr(msg_obj(iface, sel_bssid)))
                actual_ssid = _nsstr(msg_obj(iface, sel_ssid)) or best["ssid"]
                if actual_bssid and actual_bssid not in target_set:
                    # Re-associated to campus Wi-Fi, though macOS roamed to a different AP
                    return {
                        "targeted": False,
                        "switched": True,
                        "refreshed": True,
                        "ssid": actual_ssid,
                        "on_campus": True,
                        "address": last_ip,
                        "reason": "roamed_away",
                        "actual_bssid": actual_bssid,
                    }
                return {
                    "targeted": True,
                    "switched": True,
                    "refreshed": True,
                    "targeted_bssid": actual_bssid or best["bssid"],
                    "ssid": actual_ssid,
                    "rssi_dbm": best.get("rssi_dbm"),
                    "on_campus": True,
                    "address": last_ip,
                }
            return {
                "targeted": False,
                "reason": "timeout",
                "ssid": best["ssid"],
                "targeted_bssid": best["bssid"],
                "address": last_ip,
            }
        finally:
            if pool:
                msg_void(pool, objc.sel_registerName(b"drain"))
    except Exception as exc:
        return {"targeted": False, "reason": "exception", "error": str(exc)}


def ensure_campus_wifi(
    lookup_fn: Callable[[str], str] = _default_lookup,
    run_fn: Callable[[List[str]], tuple[int, str, str]] = _default_run,
    sleep_fn: Callable[[float], None] = time.sleep,
    platform: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    timeout_sec: Optional[float] = None,
    force_refresh: bool = False,
    target_bssids: Optional[Sequence[str]] = None,
    wifi_username: str = "",
    wifi_password: str = "",
    targeted_connect_fn: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Ensure Windows 10/11 or macOS is connected to XMUM Student Wi-Fi when in campus range.

    When ``force_refresh`` is True, forces a fresh Wi-Fi AP re-association even if
    already holding a 10.x.x.x IP so sticky corridor APs are dropped before check-in.
    When ``target_bssids`` are supplied and a known classroom AP is visible in scan
    radius, attempts direct targeted BSSID association first with safe fallback.
    """
    plat = platform or sys.platform
    if plat not in ("darwin", "win32"):
        return {"skipped": "unsupported_os"}

    if not force_refresh:
        initial_ip = lookup_fn(CAMPUS_HOST)
        if is_campus_ip(initial_ip):
            return {"already_on_campus": True, "on_campus": True, "address": initial_ip}

    effective_timeout = timeout_sec if timeout_sec is not None else (18.0 if force_refresh else 12.0)

    env_map = env if env is not None else os.environ
    env_cands = [s.strip() for s in str(env_map.get("XMUM_WIFI_SSIDS") or "").split(",") if s.strip()]
    candidates = env_cands or list(DEFAULT_STUDENT_SSIDS)
    norm_targets = [m for m in (normalize_bssid_str(b) for b in (target_bssids or [])) if m]

    target_ssid = select_student_ssid([], candidates)
    connect_err = ""
    try:
        if plat == "darwin":
            _, ports_out, _ = run_fn(["networksetup", "-listallhardwareports"])
            dev = parse_macos_wifi_device(ports_out)
            _, pref_out, _ = run_fn(["networksetup", "-listpreferredwirelessnetworks", dev])
            target_ssid = select_student_ssid(parse_macos_preferred(pref_out), candidates)

            pre_iface_ip = _macos_iface_ip(dev, run_fn)
            was_on_campus_iface = bool(pre_iface_ip and is_campus_ip(pre_iface_ip))
            iface_fn = lambda: _macos_iface_ip(dev, run_fn)

            if norm_targets:
                if targeted_connect_fn is not None:
                    t_res = targeted_connect_fn(
                        platform="darwin",
                        target_bssids=norm_targets,
                        candidates=candidates,
                        wifi_username=wifi_username,
                        wifi_password=wifi_password,
                        timeout=effective_timeout,
                        lookup_fn=lookup_fn,
                        run_fn=run_fn,
                        sleep_fn=sleep_fn,
                        iface_ip_fn=iface_fn,
                    )
                else:
                    t_res = _connect_macos_bssid(
                        target_bssids=norm_targets,
                        candidates=candidates,
                        wifi_username=wifi_username,
                        wifi_password=wifi_password,
                        timeout=effective_timeout,
                        lookup_fn=lookup_fn,
                        sleep_fn=sleep_fn,
                        iface_ip_fn=iface_fn,
                        run_fn=run_fn,
                    )
                if isinstance(t_res, dict) and t_res.get("on_campus"):
                    res_t = dict(t_res)
                    res_t.setdefault("switched", True)
                    res_t.setdefault("ssid", target_ssid)
                    if force_refresh:
                        res_t["refreshed"] = True
                    return res_t

            if force_refresh:
                run_fn(["networksetup", "-setairportpower", dev, "off"])
                sleep_fn(0.8)
            run_fn(["networksetup", "-setairportpower", dev, "on"])
            if force_refresh:
                sleep_fn(1.0)

            # On macOS, power-cycling lets airportd Auto-Join run WPA2 Enterprise (802.1X)
            # from Keychain. Calling `networksetup -setairportnetwork` while Auto-Join is
            # connecting disassociates 802.1X and re-associates without EAP credentials.
            skip_auto_join_wait = (not force_refresh) and (
                pre_iface_ip is None or (bool(pre_iface_ip) and not is_campus_ip(pre_iface_ip))
            )
            if not skip_auto_join_wait:
                auto_wait = effective_timeout if was_on_campus_iface else min(7.0, effective_timeout * 0.5)
                ok, last_ip, wrong_net = _wait_for_campus_network(
                    timeout=auto_wait,
                    lookup_fn=lookup_fn,
                    sleep_fn=sleep_fn,
                    iface_ip_fn=iface_fn,
                )
                if ok:
                    res: Dict[str, Any] = {"switched": True, "ssid": target_ssid, "on_campus": True, "address": last_ip}
                    if force_refresh:
                        res["refreshed"] = True
                    return res
                if was_on_campus_iface and not wrong_net:
                    return {
                        "switched": False,
                        "refreshed": True,
                        "ssid": target_ssid,
                        "on_campus": False,
                        "address": last_ip,
                        "error": "Timed out waiting for campus Wi-Fi reconnection",
                    }

            rc, _, err = run_fn(["networksetup", "-setairportnetwork", dev, target_ssid])
            if rc != 0:
                connect_err = err.strip() or "Switch failed"
                if not force_refresh:
                    return {"switched": False, "ssid": target_ssid, "on_campus": False, "error": connect_err}
            poll_iface_fn: Optional[Callable[[], Optional[str]]] = iface_fn
        else:
            _, prof_out, _ = run_fn(["netsh", "wlan", "show", "profiles"])
            saved_profiles = parse_windows_profiles(prof_out)
            target_ssid = select_student_ssid(saved_profiles, candidates)

            if norm_targets:
                if targeted_connect_fn is not None:
                    t_res = targeted_connect_fn(
                        platform="win32",
                        target_bssids=norm_targets,
                        saved_profiles=saved_profiles,
                        candidates=candidates,
                        timeout=effective_timeout,
                        lookup_fn=lookup_fn,
                        run_fn=run_fn,
                        sleep_fn=sleep_fn,
                    )
                else:
                    t_res = _connect_windows_bssid(
                        target_bssids=norm_targets,
                        saved_profiles=saved_profiles,
                        candidates=candidates,
                        timeout=effective_timeout,
                        lookup_fn=lookup_fn,
                        run_fn=run_fn,
                        sleep_fn=sleep_fn,
                    )
                if isinstance(t_res, dict) and t_res.get("on_campus"):
                    res_t = dict(t_res)
                    res_t.setdefault("switched", True)
                    res_t.setdefault("ssid", target_ssid)
                    if force_refresh:
                        res_t["refreshed"] = True
                    return res_t

            if force_refresh:
                run_fn(["netsh", "wlan", "disconnect"])
                sleep_fn(0.8)
            rc, out, err = run_fn(["netsh", "wlan", "connect", f"name={target_ssid}"])
            if rc != 0:
                connect_err = (err or out).strip() or f"Could not connect to {target_ssid}"
                if not force_refresh:
                    return {"switched": False, "ssid": target_ssid, "on_campus": False, "error": connect_err}
            poll_iface_fn = None

        ok, last_ip, _ = _wait_for_campus_network(
            timeout=effective_timeout,
            lookup_fn=lookup_fn,
            sleep_fn=sleep_fn,
            iface_ip_fn=poll_iface_fn,
        )
        if ok:
            res = {"switched": True, "ssid": target_ssid, "on_campus": True, "address": last_ip}
            if force_refresh:
                res["refreshed"] = True
            return res

        if connect_err:
            return {"switched": False, "refreshed": force_refresh, "ssid": target_ssid, "on_campus": False, "error": connect_err}
        out_res: Dict[str, Any] = {"switched": True, "ssid": target_ssid, "on_campus": False, "address": last_ip}
        if force_refresh:
            out_res["refreshed"] = True
        return out_res
    except Exception as exc:
        return {"switched": False, "ssid": target_ssid, "on_campus": False, "error": str(exc)}


def should_skip_wifi_refresh(
    classes: List[Dict[str, Any]],
    *,
    sync_enabled: bool = True,
    check_ap_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    lookup_fn: Callable[[str], str] = _default_lookup,
    run_fn: Callable[[List[str]], tuple[int, str, str]] = _default_run,
    platform: Optional[str] = None,
) -> tuple[bool, str]:
    """Return ``(skip, reason)`` when already on campus Wi-Fi & classroom AP (or nothing open)."""
    host_ip = lookup_fn(CAMPUS_HOST)
    if not is_campus_ip(host_ip):
        return False, ""

    plat = platform or sys.platform
    if plat == "darwin":
        try:
            _, ports_out, _ = run_fn(["networksetup", "-listallhardwareports"])
            dev = parse_macos_wifi_device(ports_out)
            iface_ip = _macos_iface_ip(dev, run_fn)
            if iface_ip is not None and not is_campus_ip(iface_ip):
                return False, ""
        except Exception:
            pass

    from .client import is_open_for_student

    open_classes = [c for c in (classes or []) if is_open_for_student(c)]
    if not open_classes:
        return True, "No open class needing Wi-Fi refresh"

    if check_ap_fn is not None:
        for cls in open_classes:
            room = str(cls.get("roomName") or "").strip()
            if not room:
                continue
            try:
                res = check_ap_fn(room, sync_enabled=sync_enabled)
                if res.get("status") == "matched":
                    return True, f"Already on classroom AP ({room})"
            except Exception:
                pass

    return False, ""

"""Cross-platform Campus Wi-Fi detection and auto-switching (Windows 10/11 & macOS)."""
from __future__ import annotations

import ctypes
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
from xml.sax.saxutils import escape as _xml_escape

from .srun import ensure_srun_portal_login, is_enterprise_campus_ssid, is_open_campus_ssid

DEFAULT_STUDENT_SSIDS = ["Student-5G", "student 5g", "Student", "student"]
CAMPUS_HOST = "acad.xmu.edu.my"
_FORBIDDEN_MAC_BYTES = (b"\x00" * 6, b"\xff" * 6)
_MIN_TARGET_RSSI_DBM = -120
_MIN_TARGET_SIGNAL_PCT = 1
_WEAK_SIGNAL_RSSI_DBM = -85
_WEAK_SIGNAL_PCT = 24
_WEAK_TARGET_TIMEOUT_SEC = 8.0
_WLAN_PROFILE_USER = 0x2
_MACOS_KEYCHAIN_DOMAIN_USER = 1


def default_wifi_state_path(platform: Optional[str] = None) -> Path:
    plat = platform or sys.platform
    if plat == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "XMUM-Attendance" / "wifi_state.json"
    return Path.home() / ".xmum-attendance-wifi-state.json"


def load_last_wifi_user(
    *,
    state_path: Optional[Path] = None,
    platform: Optional[str] = None,
) -> str:
    """Return the last Student ID known to have signed in on campus Wi-Fi, or ''."""
    target = state_path or default_wifi_state_path(platform=platform)
    if not target.is_file():
        return ""
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return str(raw.get("wifi_user") or "").strip().upper()
    except Exception:
        pass
    return ""


def save_last_wifi_user(
    username: str,
    *,
    state_path: Optional[Path] = None,
    platform: Optional[str] = None,
) -> Optional[Path]:
    """Record the Student ID currently authenticated on campus Wi-Fi (never stores passwords)."""
    clean_u = str(username or "").strip().upper()
    if not clean_u:
        return None
    target = state_path or default_wifi_state_path(platform=platform)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"wifi_user": clean_u}, indent=2), encoding="utf-8")
        if (platform or sys.platform) != "win32":
            try:
                os.chmod(target, 0o600)
            except Exception:
                pass
        return target
    except Exception:
        return None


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


def bssid_physical_ap_base(bssid: Any) -> str:
    """Return the 32-MAC physical AP hardware block base (`last_byte & 0xE0`) for dual-band APs."""
    mac = normalize_bssid_str(bssid)
    if not mac:
        return ""
    parts = mac.split(":")
    return f"{':'.join(parts[:5])}:{(int(parts[5], 16) & 0xE0):02x}"


def select_best_visible_room_ap(
    visible_aps: Sequence[Dict[str, Any]],
    target_bssids: Sequence[str],
    *,
    candidates: Sequence[str] = DEFAULT_STUDENT_SSIDS,
    min_rssi_dbm: int = _MIN_TARGET_RSSI_DBM,
    min_signal_pct: int = _MIN_TARGET_SIGNAL_PCT,
) -> List[Dict[str, Any]]:
    """Return visible campus APs matching target classroom BSSIDs (or same physical AP block), strongest-first."""
    target_set = {m for m in (normalize_bssid_str(b) for b in (target_bssids or [])) if m}
    if not target_set:
        return []
    target_blocks = {blk for blk in (bssid_physical_ap_base(m) for m in target_set) if blk}

    cand_list = [str(s or "").strip().lower() for s in (candidates or []) if str(s or "").strip()]
    cand_set = set(cand_list)
    best_by_key: Dict[tuple[str, str], tuple[float, int, Dict[str, Any]]] = {}

    for item in visible_aps or []:
        mac = normalize_bssid_str(item.get("bssid"))
        if not mac:
            continue
        is_exact = mac in target_set
        if not is_exact and bssid_physical_ap_base(mac) not in target_blocks:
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
        exact_rank = 0 if is_exact else 1
        key = (ssid_low, mac)
        normalized_item = dict(item, ssid=ssid, bssid=mac)
        prev = best_by_key.get(key)
        if prev is None or (-exact_rank, score, -ssid_rank) > (-prev[0], prev[1], -prev[2]):
            best_by_key[key] = (exact_rank, score, ssid_rank, normalized_item)

    ranked = sorted(best_by_key.values(), key=lambda t: (t[0], -t[1], t[2], t[3]["bssid"]))
    return [t[3] for t in ranked]


def select_best_visible_campus_aps(
    visible_aps: Sequence[Dict[str, Any]],
    *,
    candidates: Sequence[str] = DEFAULT_STUDENT_SSIDS,
    min_rssi_dbm: int = _MIN_TARGET_RSSI_DBM,
    min_signal_pct: int = _MIN_TARGET_SIGNAL_PCT,
) -> List[Dict[str, Any]]:
    """Return all visible campus APs matching ``candidates``, ordered strongest-first."""
    cand_list = [str(s or "").strip().lower() for s in (candidates or []) if str(s or "").strip()]
    cand_set = set(cand_list)
    scored: List[tuple[float, int, str, Dict[str, Any]]] = []

    for idx, item in enumerate(visible_aps or []):
        ssid = str(item.get("ssid") or "").strip()
        ssid_low = ssid.lower()
        if not ssid_low or (cand_set and ssid_low not in cand_set):
            continue

        rssi_raw = item.get("rssi_dbm")
        sig_raw = item.get("signal_pct")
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
        score = eff_dbm + (3.0 if "5g" in ssid_low else 0.0)
        mac = normalize_bssid_str(item.get("bssid"))
        normalized_item = dict(item, ssid=ssid, bssid=mac)
        scored.append((score, ssid_rank, mac or f"idx:{idx:04d}", normalized_item))

    scored.sort(key=lambda t: (-t[0], t[1], t[2]))
    return [t[3] for t in scored]


def build_windows_open_profile_xml(ssid: str) -> str:
    """Build a Windows WLANProfile XML for XMUM's open captive-portal 'Student' Wi-Fi."""
    clean_ssid = str(ssid or "").strip()
    if not clean_ssid:
        raise ValueError("SSID is required")
    esc_ssid = _xml_escape(clean_ssid)
    hex_ssid = clean_ssid.encode("utf-8").hex().upper()
    return (
        '<?xml version="1.0"?>\n'
        '<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">\n'
        f"  <name>{esc_ssid}</name>\n"
        "  <SSIDConfig>\n"
        "    <SSID>\n"
        f"      <hex>{hex_ssid}</hex>\n"
        f"      <name>{esc_ssid}</name>\n"
        "    </SSID>\n"
        "  </SSIDConfig>\n"
        "  <connectionType>ESS</connectionType>\n"
        "  <connectionMode>auto</connectionMode>\n"
        "  <MSM>\n"
        "    <security>\n"
        "      <authEncryption>\n"
        "        <authentication>open</authentication>\n"
        "        <encryption>none</encryption>\n"
        "        <useOneX>false</useOneX>\n"
        "      </authEncryption>\n"
        "    </security>\n"
        "  </MSM>\n"
        "</WLANProfile>\n"
    )


def build_windows_enterprise_profile_xml(ssid: str) -> str:
    """Build a Windows WLANProfile XML for WPA2-Enterprise (PEAP-MSCHAPv2)."""
    clean_ssid = str(ssid or "").strip()
    if not clean_ssid:
        raise ValueError("SSID is required")
    esc_ssid = _xml_escape(clean_ssid)
    hex_ssid = clean_ssid.encode("utf-8").hex().upper()
    return (
        '<?xml version="1.0"?>\n'
        '<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">\n'
        f"  <name>{esc_ssid}</name>\n"
        "  <SSIDConfig>\n"
        "    <SSID>\n"
        f"      <hex>{hex_ssid}</hex>\n"
        f"      <name>{esc_ssid}</name>\n"
        "    </SSID>\n"
        "  </SSIDConfig>\n"
        "  <connectionType>ESS</connectionType>\n"
        "  <connectionMode>auto</connectionMode>\n"
        "  <MSM>\n"
        "    <security>\n"
        "      <authEncryption>\n"
        "        <authentication>WPA2</authentication>\n"
        "        <encryption>AES</encryption>\n"
        "        <useOneX>true</useOneX>\n"
        "      </authEncryption>\n"
        '      <OneX xmlns="http://www.microsoft.com/networking/OneX/v1">\n'
        "        <cacheUserData>true</cacheUserData>\n"
        "        <authMode>user</authMode>\n"
        "        <EAPConfig>\n"
        '          <EapHostConfig xmlns="http://www.microsoft.com/provisioning/EapHostConfig">\n'
        "            <EapMethod>\n"
        '              <Type xmlns="http://www.microsoft.com/provisioning/EapCommon">25</Type>\n'
        '              <VendorId xmlns="http://www.microsoft.com/provisioning/EapCommon">0</VendorId>\n'
        '              <VendorType xmlns="http://www.microsoft.com/provisioning/EapCommon">0</VendorType>\n'
        '              <AuthorId xmlns="http://www.microsoft.com/provisioning/EapCommon">0</AuthorId>\n'
        "            </EapMethod>\n"
        '            <Config xmlns="http://www.microsoft.com/provisioning/EapHostConfig">\n'
        '              <Eap xmlns="http://www.microsoft.com/provisioning/BaseEapConnectionPropertiesV1">\n'
        "                <Type>25</Type>\n"
        '                <EapType xmlns="http://www.microsoft.com/provisioning/MsPeapConnectionPropertiesV1">\n'
        "                  <ServerValidation>\n"
        "                    <DisableUserPromptForServerValidation>false</DisableUserPromptForServerValidation>\n"
        "                  </ServerValidation>\n"
        "                  <FastReconnect>true</FastReconnect>\n"
        "                  <InnerEapOptional>false</InnerEapOptional>\n"
        '                  <Eap xmlns="http://www.microsoft.com/provisioning/BaseEapConnectionPropertiesV1">\n'
        "                    <Type>26</Type>\n"
        '                    <EapType xmlns="http://www.microsoft.com/provisioning/MsChapV2ConnectionPropertiesV1">\n'
        "                      <UseWinLogonCredentials>false</UseWinLogonCredentials>\n"
        "                    </EapType>\n"
        "                  </Eap>\n"
        "                  <EnableQuarantineChecks>false</EnableQuarantineChecks>\n"
        "                  <RequireCryptoBinding>false</RequireCryptoBinding>\n"
        "                </EapType>\n"
        "              </Eap>\n"
        "            </Config>\n"
        "          </EapHostConfig>\n"
        "        </EAPConfig>\n"
        "      </OneX>\n"
        "    </security>\n"
        "  </MSM>\n"
        "</WLANProfile>\n"
    )


def build_windows_eap_user_xml(username: str, password: str) -> str:
    """Build a Windows EapHostUserCredentials XML for PEAP-MSCHAPv2 (kept in memory only)."""
    clean_user = str(username or "").strip()
    clean_pass = str(password or "")
    if not clean_user or not clean_pass:
        raise ValueError("Username and password are required")
    esc_user = _xml_escape(clean_user)
    esc_pass = _xml_escape(clean_pass)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<EapHostUserCredentials xmlns="http://www.microsoft.com/provisioning/EapHostUserCredentials"'
        ' xmlns:eapCommon="http://www.microsoft.com/provisioning/EapCommon"'
        ' xmlns:baseEap="http://www.microsoft.com/provisioning/BaseEapMethodUserCredentials">\n'
        "  <EapMethod>\n"
        "    <eapCommon:Type>25</eapCommon:Type>\n"
        "    <eapCommon:AuthorId>0</eapCommon:AuthorId>\n"
        "  </EapMethod>\n"
        '  <Credentials xmlns:eapUser="http://www.microsoft.com/provisioning/EapUserPropertiesV1"'
        ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
        ' xmlns:baseEap="http://www.microsoft.com/provisioning/BaseEapUserPropertiesV1"'
        ' xmlns:MsPeap="http://www.microsoft.com/provisioning/MsPeapUserPropertiesV1"'
        ' xmlns:MsChapV2="http://www.microsoft.com/provisioning/MsChapV2UserPropertiesV1">\n'
        "    <baseEap:Eap>\n"
        "      <baseEap:Type>25</baseEap:Type>\n"
        "      <MsPeap:EapType>\n"
        f"        <MsPeap:RoutingIdentity>{esc_user}</MsPeap:RoutingIdentity>\n"
        "        <baseEap:Eap>\n"
        "          <baseEap:Type>26</baseEap:Type>\n"
        "          <MsChapV2:EapType>\n"
        f"            <MsChapV2:Username>{esc_user}</MsChapV2:Username>\n"
        f"            <MsChapV2:Password>{esc_pass}</MsChapV2:Password>\n"
        "            <MsChapV2:LogonDomain></MsChapV2:LogonDomain>\n"
        "          </MsChapV2:EapType>\n"
        "        </baseEap:Eap>\n"
        "      </MsPeap:EapType>\n"
        "    </baseEap:Eap>\n"
        "  </Credentials>\n"
        "</EapHostUserCredentials>\n"
    )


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


def _wlanapi_provision_profile(
    ssid: str,
    username: str,
    password: str,
) -> tuple[bool, str]:
    """Create/update a Windows WPA2-Enterprise (PEAP-MSCHAPv2) profile + EAP user credentials in memory."""
    if sys.platform != "win32":
        return False, "not_windows"
    clean_ssid = str(ssid or "").strip()
    clean_user = str(username or "").strip()
    clean_pass = str(password or "")
    if not clean_ssid or not clean_user or not clean_pass:
        return False, "invalid_args"

    is_open = is_open_campus_ssid(clean_ssid)
    profile_xml = build_windows_open_profile_xml(clean_ssid) if is_open else build_windows_enterprise_profile_xml(clean_ssid)
    user_xml = "" if is_open else build_windows_eap_user_xml(clean_user, clean_pass)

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
        wlanapi.WlanSetProfile.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_WinGuid),
            ctypes.c_uint32,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        wlanapi.WlanSetProfile.restype = ctypes.c_uint32
        wlanapi.WlanSetProfileEapXmlUserData.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_WinGuid),
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_wchar_p,
            ctypes.c_void_p,
        ]
        wlanapi.WlanSetProfileEapXmlUserData.restype = ctypes.c_uint32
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
            if int(arr_ptr[i].isState) == 1:
                chosen_guid = arr_ptr[i].InterfaceGuid
                break

        reason_code = ctypes.c_uint32(0)
        rc = int(
            wlanapi.WlanSetProfile(
                handle,
                ctypes.byref(chosen_guid),
                0,  # All-user profile (matches Windows Wi-Fi flyout default)
                profile_xml,
                None,
                1,  # bOverwrite = TRUE
                None,
                ctypes.byref(reason_code),
            )
        )
        if rc != 0:
            # Non-admin fallback: create a per-user WLAN profile for the current Windows account
            reason_code = ctypes.c_uint32(0)
            rc = int(
                wlanapi.WlanSetProfile(
                    handle,
                    ctypes.byref(chosen_guid),
                    _WLAN_PROFILE_USER,
                    profile_xml,
                    None,
                    1,
                    None,
                    ctypes.byref(reason_code),
                )
            )
        if rc != 0:
            return False, f"WlanSetProfile error {rc} (reason {reason_code.value})"

        if is_open:
            return True, ""

        # dwFlags=0 stores EAP credentials for the current logged-in Windows user (no admin needed)
        rc = int(
            wlanapi.WlanSetProfileEapXmlUserData(
                handle,
                ctypes.byref(chosen_guid),
                clean_ssid,
                0,
                user_xml,
                None,
            )
        )
        if rc != 0:
            return False, f"WlanSetProfileEapXmlUserData error {rc}"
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


def _wlanapi_delete_profile(profile_name: str) -> tuple[bool, str]:
    """Delete a saved Windows WLAN profile via wlanapi.dll."""
    if sys.platform != "win32":
        return False, "not_windows"
    clean_name = str(profile_name or "").strip()
    if not clean_name:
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
        wlanapi.WlanDeleteProfile.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_WinGuid),
            ctypes.c_wchar_p,
            ctypes.c_void_p,
        ]
        wlanapi.WlanDeleteProfile.restype = ctypes.c_uint32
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
            if int(arr_ptr[i].isState) == 1:
                chosen_guid = arr_ptr[i].InterfaceGuid
                break
        rc = int(wlanapi.WlanDeleteProfile(handle, ctypes.byref(chosen_guid), clean_name, None))
        if rc != 0:
            return False, f"WlanDeleteProfile error {rc}"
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


def _forget_windows_campus_profiles(
    *,
    saved_profiles: Sequence[str],
    candidates: Sequence[str],
    run_fn: Callable[[List[str]], tuple[int, str, str]],
    wlan_delete_fn: Optional[Callable[[str], tuple[bool, str]]] = None,
) -> List[str]:
    """Disconnect and delete all saved Windows profiles matching exact campus SSIDs."""
    cand_lower = {str(s or "").strip().lower() for s in (candidates or []) if str(s or "").strip()}
    targets: List[str] = []
    seen_lower: set[str] = set()
    for prof in saved_profiles or []:
        clean = str(prof or "").strip()
        low = clean.lower()
        if clean and low in cand_lower and low not in seen_lower:
            seen_lower.add(low)
            targets.append(clean)

    run_fn(["netsh", "wlan", "disconnect"])
    deleter = wlan_delete_fn
    if deleter is None and sys.platform == "win32" and run_fn is _default_run:
        deleter = _wlanapi_delete_profile

    forgotten: List[str] = []
    for prof in targets:
        rc, _, _ = run_fn(["netsh", "wlan", "delete", "profile", f"name={prof}"])
        if rc == 0:
            forgotten.append(prof)
        elif deleter is not None:
            ok_del, _ = deleter(prof)
            if ok_del:
                forgotten.append(prof)
    return forgotten


def _forget_macos_campus_networks(
    *,
    dev: str,
    preferred_networks: Sequence[str],
    candidates: Sequence[str],
    run_fn: Callable[[List[str]], tuple[int, str, str]],
) -> List[str]:
    """Remove saved campus SSIDs from macOS preferred wireless networks (best-effort)."""
    cand_lower = {str(s or "").strip().lower() for s in (candidates or []) if str(s or "").strip()}
    targets: List[str] = []
    seen_lower: set[str] = set()
    for prof in preferred_networks or []:
        clean = str(prof or "").strip()
        low = clean.lower()
        if clean and low in cand_lower and low not in seen_lower:
            seen_lower.add(low)
            targets.append(clean)

    removed: List[str] = []
    for prof in targets:
        try:
            rc, _, _ = run_fn(["networksetup", "-removepreferredwirelessnetwork", dev, prof])
            if rc == 0:
                removed.append(prof)
        except Exception:
            pass
    return removed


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
    abort_on_non_campus_ip: bool = False,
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
        if iface_ip == "" or (iface_ip is not None and iface_ip.startswith("169.254.")):
            # Interface has no DHCP IP yet (or transient APIPA link-local); keep polling.
            pass
        elif iface_ip is not None and not is_campus_ip(iface_ip):
            if abort_on_non_campus_ip:
                return False, last_ip, True
            # Explicit switch may still show stale pre-handoff IP briefly; wait for DHCP.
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
    srun_login_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    skip_srun: bool = False,
) -> Dict[str, Any]:
    """Scan visible campus APs on macOS CoreWLAN and associate directly to the classroom BSSID.

    Supports both Open ('Student' + Srun3000 captive portal) and WPA2-Enterprise ('Student-5G').
    """
    if sys.platform != "darwin" or run_fn is not _default_run:
        return {"targeted": False, "reason": "corewlan_unavailable"}
    user_str = str(wifi_username or "").strip()
    pass_str = str(wifi_password or "")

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
        msg_supports_sec = ctypes.CFUNCTYPE(
            ctypes.c_bool,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_long,
        )(("objc_msgSend", objc))
        msg_scan = ctypes.CFUNCTYPE(
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )(("objc_msgSend", objc))
        msg_assoc_open = ctypes.CFUNCTYPE(
            ctypes.c_bool,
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
            sel_supports_sec = objc.sel_registerName(b"supportsSecurity:")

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
            net_ptr = best["_network_ptr"]
            supports_none = bool(msg_supports_sec(net_ptr, sel_supports_sec, 0))
            supports_ent = any(bool(msg_supports_sec(net_ptr, sel_supports_sec, sec)) for sec in (7, 8, 9, 10, 12))
            is_open_net = (supports_none and not supports_ent) or (not supports_ent and is_open_campus_ssid(best["ssid"]))

            if (not is_open_net) and (not user_str or not pass_str):
                return {"targeted": False, "reason": "missing_credentials"}

            # Disassociate first so airportd does not short-circuit on the current corridor BSSID
            msg_void(iface, objc.sel_registerName(b"disassociate"))
            sleep_fn(0.4)

            sel_assoc_open = objc.sel_registerName(b"associateToNetwork:password:error:")
            sel_assoc_ent = objc.sel_registerName(b"associateToEnterpriseNetwork:identity:username:password:error:")
            assoc_err = ctypes.c_void_p(0)
            used_open = False
            if is_open_net:
                used_open = True
                ok_assoc = bool(msg_assoc_open(iface, sel_assoc_open, net_ptr, None, ctypes.byref(assoc_err)))
            else:
                cls_nsstring = objc.objc_getClass(b"NSString")
                sel_from_utf8 = objc.sel_registerName(b"stringWithUTF8String:")
                ns_user = msg_nsstr(cls_nsstring, sel_from_utf8, user_str.encode("utf-8"))
                ns_pass = msg_nsstr(cls_nsstring, sel_from_utf8, pass_str.encode("utf-8"))
                if not ns_user or not ns_pass:
                    return {"targeted": False, "reason": "nsstring_failed"}
                ok_assoc = bool(
                    msg_assoc(
                        iface,
                        sel_assoc_ent,
                        net_ptr,
                        None,
                        ns_user,
                        ns_pass,
                        ctypes.byref(assoc_err),
                    )
                )
                if not ok_assoc and assoc_err.value:
                    err_try = _nsstr(msg_obj(assoc_err.value, objc.sel_registerName(b"localizedDescription")))
                    if "eapol" in err_try.lower():
                        # Fallback for Open captive-portal network misclassified as Enterprise
                        assoc_err = ctypes.c_void_p(0)
                        used_open = True
                        ok_assoc = bool(msg_assoc_open(iface, sel_assoc_open, net_ptr, None, ctypes.byref(assoc_err)))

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
                srun_auth_ok = False
                if used_open and not skip_srun and user_str and pass_str:
                    srun_fn = srun_login_fn or ensure_srun_portal_login
                    cur_ip = (iface_ip_fn() or "") if iface_ip_fn is not None else ""
                    srun_res = srun_fn(user_str, pass_str, ip=cur_ip, force_reauth=False)
                    if isinstance(srun_res, dict):
                        if srun_res.get("auth_failed"):
                            return {
                                "targeted": False,
                                "switched": False,
                                "auth_failed": True,
                                "ssid": actual_ssid,
                                "on_campus": False,
                                "error": srun_res.get("error") or f"Portal rejected login on {actual_ssid}",
                            }
                        srun_auth_ok = bool(srun_res.get("ok"))
                target_blocks = {blk for blk in (bssid_physical_ap_base(m) for m in target_set) if blk}
                if actual_bssid and actual_bssid not in target_set and bssid_physical_ap_base(actual_bssid) not in target_blocks:
                    # Re-associated to campus Wi-Fi, though macOS roamed to a different AP
                    return {
                        "targeted": False,
                        "switched": True,
                        "refreshed": True,
                        "ssid": actual_ssid,
                        "on_campus": True,
                        "srun_authenticated": srun_auth_ok,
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
                    "srun_authenticated": srun_auth_ok,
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


def _connect_macos_enterprise(
    *,
    candidates: Sequence[str],
    wifi_username: str,
    wifi_password: str,
    timeout: float,
    lookup_fn: Callable[[str], str],
    sleep_fn: Callable[[float], None],
    iface_ip_fn: Optional[Callable[[], Optional[str]]],
    target_bssids: Optional[Sequence[str]] = None,
    forget_first: bool = False,
    run_fn: Callable[[List[str]], tuple[int, str, str]] = _default_run,
    srun_login_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    skip_srun: bool = False,
) -> Dict[str, Any]:
    """Connect macOS directly to campus Wi-Fi via CoreWLAN (Open 'Student' + Srun or Enterprise 'Student-5G').

    Uses directed ``scanForNetworksWithName:error:`` so first-time auto-connect and
    wrong-student recovery work even without Location Services / BSSID visibility, while
    still preferring a matching classroom BSSID whenever Location Services exposes BSSIDs.
    """
    if sys.platform != "darwin" or run_fn is not _default_run:
        return {"connected": False, "on_campus": False, "reason": "corewlan_unavailable"}
    user_str = str(wifi_username or "").strip()
    pass_str = str(wifi_password or "")
    if not user_str or not pass_str:
        return {"connected": False, "on_campus": False, "reason": "missing_credentials"}

    cand_list = [str(s or "").strip() for s in (candidates or DEFAULT_STUDENT_SSIDS) if str(s or "").strip()]
    if not cand_list:
        return {"connected": False, "on_campus": False, "reason": "no_candidates"}
    target_set = {m for m in (normalize_bssid_str(b) for b in (target_bssids or [])) if m}

    try:
        objc = ctypes.cdll.LoadLibrary("/usr/lib/libobjc.A.dylib")
        ctypes.cdll.LoadLibrary("/System/Library/Frameworks/Foundation.framework/Foundation")
        cw = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreWLAN.framework/CoreWLAN")
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]

        msg_obj = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_void = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_bool = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_ulong = ctypes.CFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_long = ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_cstr = ctypes.CFUNCTYPE(ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_idx = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(("objc_msgSend", objc))
        msg_nsstr = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p)(("objc_msgSend", objc))
        msg_nsdata = ctypes.CFUNCTYPE(
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_ulong
        )(("objc_msgSend", objc))
        msg_supports_sec = ctypes.CFUNCTYPE(
            ctypes.c_bool,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_long,
        )(("objc_msgSend", objc))
        msg_set_power = ctypes.CFUNCTYPE(
            ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool, ctypes.POINTER(ctypes.c_void_p)
        )(("objc_msgSend", objc))
        msg_scan = ctypes.CFUNCTYPE(
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )(("objc_msgSend", objc))
        msg_assoc_open = ctypes.CFUNCTYPE(
            ctypes.c_bool,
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
        cls_nsstring = objc.objc_getClass(b"NSString")
        cls_nsdata = objc.objc_getClass(b"NSData")
        sel_from_utf8 = objc.sel_registerName(b"stringWithUTF8String:")
        sel_data_bytes = objc.sel_registerName(b"dataWithBytes:length:")

        def _nsstr(ptr: Any) -> str:
            if not ptr:
                return ""
            raw = msg_cstr(ptr, sel_utf8)
            return raw.decode("utf-8", errors="ignore").strip() if raw else ""

        def _make_nsstr(text: str) -> Any:
            return msg_nsstr(cls_nsstring, sel_from_utf8, text.encode("utf-8"))

        def _make_nsdata(text: str) -> Any:
            raw = text.encode("utf-8")
            return msg_nsdata(cls_nsdata, sel_data_bytes, raw, len(raw))

        def _delete_eap_keychain(ssids: Sequence[str]) -> None:
            if not hasattr(cw, "CWKeychainDeleteWiFiEAPUsernameAndPassword"):
                return
            try:
                fn = cw.CWKeychainDeleteWiFiEAPUsernameAndPassword
                fn.argtypes = [ctypes.c_long, ctypes.c_void_p]
                fn.restype = ctypes.c_int32
                for s in ssids:
                    if is_open_campus_ssid(s):
                        continue
                    ns_d = _make_nsdata(s)
                    if ns_d:
                        try:
                            fn(_MACOS_KEYCHAIN_DOMAIN_USER, ns_d)
                        except Exception:
                            pass
            except Exception:
                pass

        def _set_eap_keychain(ssid: str, ns_user: Any, ns_pass: Any) -> None:
            if not ssid or is_open_campus_ssid(ssid) or not hasattr(cw, "CWKeychainSetWiFiEAPUsernameAndPassword"):
                return
            try:
                fn = cw.CWKeychainSetWiFiEAPUsernameAndPassword
                fn.argtypes = [ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
                fn.restype = ctypes.c_int32
                ns_d = _make_nsdata(ssid)
                if ns_d:
                    fn(_MACOS_KEYCHAIN_DOMAIN_USER, ns_d, ns_user, ns_pass)
            except Exception:
                pass

        cls_pool = objc.objc_getClass(b"NSAutoreleasePool")
        pool = msg_obj(msg_obj(cls_pool, objc.sel_registerName(b"alloc")), objc.sel_registerName(b"init")) if cls_pool else None
        try:
            cls_client = objc.objc_getClass(b"CWWiFiClient")
            if not cls_client:
                return {"connected": False, "on_campus": False, "reason": "corewlan_unavailable"}
            client = msg_obj(cls_client, objc.sel_registerName(b"sharedWiFiClient"))
            iface = msg_obj(client, objc.sel_registerName(b"interface")) if client else None
            if not iface:
                return {"connected": False, "on_campus": False, "reason": "no_interface"}
            if not msg_bool(iface, objc.sel_registerName(b"powerOn")):
                pwr_err = ctypes.c_void_p(0)
                if not msg_set_power(iface, objc.sel_registerName(b"setPower:error:"), True, ctypes.byref(pwr_err)):
                    return {"connected": False, "on_campus": False, "reason": "wifi_power_off"}
                sleep_fn(1.0)

            sel_all_objs = objc.sel_registerName(b"allObjects")
            sel_count = objc.sel_registerName(b"count")
            sel_obj_at = objc.sel_registerName(b"objectAtIndex:")
            sel_ssid = objc.sel_registerName(b"ssid")
            sel_bssid = objc.sel_registerName(b"bssid")
            sel_rssi = objc.sel_registerName(b"rssiValue")
            sel_scan = objc.sel_registerName(b"scanForNetworksWithName:error:")
            sel_supports_sec = objc.sel_registerName(b"supportsSecurity:")

            if forget_first:
                msg_void(iface, objc.sel_registerName(b"disassociate"))
                _delete_eap_keychain(cand_list)
                sleep_fn(0.4)

            best: Optional[Dict[str, Any]] = None
            matched_target = False

            # 1. If target classroom BSSIDs are known, check wildcard scan first (when Location Services is allowed)
            if target_set:
                scan_err = ctypes.c_void_p(0)
                nets = msg_scan(iface, sel_scan, None, ctypes.byref(scan_err))
                if nets:
                    arr = msg_obj(nets, sel_all_objs)
                    count = int(msg_ulong(arr, sel_count)) if arr else 0
                    visible_wild: List[Dict[str, Any]] = []
                    for i in range(count):
                        net_ptr = msg_idx(arr, sel_obj_at, i)
                        if not net_ptr:
                            continue
                        ssid_val = _nsstr(msg_obj(net_ptr, sel_ssid))
                        bssid_val = normalize_bssid_str(_nsstr(msg_obj(net_ptr, sel_bssid)))
                        rssi_val = int(msg_long(net_ptr, sel_rssi))
                        visible_wild.append(
                            {
                                "ssid": ssid_val,
                                "bssid": bssid_val,
                                "rssi_dbm": rssi_val if -120 <= rssi_val < 0 else None,
                                "_network_ptr": net_ptr,
                            }
                        )
                    target_matches = select_best_visible_room_ap(visible_wild, list(target_set), candidates=cand_list)
                    if target_matches:
                        best = target_matches[0]
                        matched_target = True

            # 2. Directed SSID scan (works even when Location Services is off and BSSID/SSID are redacted)
            if best is None:
                visible_directed: List[Dict[str, Any]] = []
                for cand in cand_list:
                    ns_cand = _make_nsstr(cand)
                    if not ns_cand:
                        continue
                    scan_err = ctypes.c_void_p(0)
                    nets = msg_scan(iface, sel_scan, ns_cand, ctypes.byref(scan_err))
                    if not nets:
                        continue
                    arr = msg_obj(nets, sel_all_objs)
                    count = int(msg_ulong(arr, sel_count)) if arr else 0
                    for i in range(count):
                        net_ptr = msg_idx(arr, sel_obj_at, i)
                        if not net_ptr:
                            continue
                        ssid_val = _nsstr(msg_obj(net_ptr, sel_ssid)) or cand
                        bssid_val = normalize_bssid_str(_nsstr(msg_obj(net_ptr, sel_bssid)))
                        rssi_val = int(msg_long(net_ptr, sel_rssi))
                        visible_directed.append(
                            {
                                "ssid": ssid_val,
                                "bssid": bssid_val,
                                "rssi_dbm": rssi_val if -120 <= rssi_val < 0 else None,
                                "_network_ptr": net_ptr,
                            }
                        )
                if target_set and visible_directed:
                    t_hits = select_best_visible_room_ap(visible_directed, list(target_set), candidates=cand_list)
                    if t_hits:
                        best = t_hits[0]
                        matched_target = True
                if best is None and visible_directed:
                    ranked_all = select_best_visible_campus_aps(visible_directed, candidates=cand_list)
                    if ranked_all:
                        best = ranked_all[0]

            if best is None:
                return {"connected": False, "on_campus": False, "reason": "no_campus_network_visible"}

            net_ptr = best["_network_ptr"]
            supports_none = bool(msg_supports_sec(net_ptr, sel_supports_sec, 0))
            supports_ent = any(bool(msg_supports_sec(net_ptr, sel_supports_sec, sec)) for sec in (7, 8, 9, 10, 12))
            is_open_net = (supports_none and not supports_ent) or (not supports_ent and is_open_campus_ssid(best["ssid"]))

            if not forget_first:
                msg_void(iface, objc.sel_registerName(b"disassociate"))
                sleep_fn(0.4)

            sel_assoc_open = objc.sel_registerName(b"associateToNetwork:password:error:")
            sel_assoc_ent = objc.sel_registerName(b"associateToEnterpriseNetwork:identity:username:password:error:")
            assoc_err = ctypes.c_void_p(0)
            used_open = False
            ns_user = None
            ns_pass = None

            if is_open_net:
                used_open = True
                ok_assoc = bool(msg_assoc_open(iface, sel_assoc_open, net_ptr, None, ctypes.byref(assoc_err)))
            else:
                ns_user = _make_nsstr(user_str)
                ns_pass = _make_nsstr(pass_str)
                if not ns_user or not ns_pass:
                    return {"connected": False, "on_campus": False, "reason": "nsstring_failed"}
                ok_assoc = bool(
                    msg_assoc(
                        iface,
                        sel_assoc_ent,
                        net_ptr,
                        None,
                        ns_user,
                        ns_pass,
                        ctypes.byref(assoc_err),
                    )
                )
                if not ok_assoc and assoc_err.value:
                    err_try = _nsstr(msg_obj(assoc_err.value, objc.sel_registerName(b"localizedDescription")))
                    if "eapol" in err_try.lower():
                        # Self-heal if network is actually Open captive-portal (no 802.1X EAPOL)
                        assoc_err = ctypes.c_void_p(0)
                        used_open = True
                        ok_assoc = bool(msg_assoc_open(iface, sel_assoc_open, net_ptr, None, ctypes.byref(assoc_err)))

            if not ok_assoc:
                err_desc = ""
                err_code = 0
                if assoc_err.value:
                    err_desc = _nsstr(msg_obj(assoc_err.value, objc.sel_registerName(b"localizedDescription")))
                    try:
                        err_code = int(msg_long(assoc_err.value, objc.sel_registerName(b"code")))
                    except Exception:
                        err_code = 0
                desc_l = err_desc.lower()
                transient_err = any(tok in desc_l for tok in ("timeout", "timed out", "not found", "busy", "unreachable"))
                auth_kw = any(tok in desc_l for tok in ("auth", "password", "credential", "802.1x", "eap", "supplicant"))
                is_auth_fail = (not used_open) and (not transient_err) and (
                    err_code in (-3907, -3912, -3913) or auth_kw
                )
                return {
                    "connected": False,
                    "on_campus": False,
                    "auth_failed": is_auth_fail,
                    "reason": "associate_failed",
                    "ssid": best["ssid"],
                    "error": err_desc or f"Could not authenticate to {best['ssid']}",
                }

            # Best-effort save student's 802.1X credentials into user keychain for Enterprise SSIDs only
            if (not used_open) and ns_user and ns_pass:
                _set_eap_keychain(best["ssid"], ns_user, ns_pass)

            max_wait = _WEAK_TARGET_TIMEOUT_SEC if _is_weak_ap_signal(best) else 16.0
            on_campus, last_ip, _ = _wait_for_campus_network(
                timeout=min(max_wait, max(6.0, float(timeout))),
                lookup_fn=lookup_fn,
                sleep_fn=sleep_fn,
                iface_ip_fn=iface_ip_fn,
            )
            if on_campus:
                actual_bssid = normalize_bssid_str(_nsstr(msg_obj(iface, sel_bssid)))
                actual_ssid = _nsstr(msg_obj(iface, sel_ssid)) or best["ssid"]
                srun_ok = False
                if used_open and not skip_srun:
                    srun_fn = srun_login_fn or ensure_srun_portal_login
                    cur_ip = (iface_ip_fn() or "") if iface_ip_fn is not None else ""
                    srun_res = srun_fn(user_str, pass_str, ip=cur_ip, force_reauth=bool(forget_first))
                    if isinstance(srun_res, dict):
                        if srun_res.get("auth_failed"):
                            return {
                                "connected": False,
                                "on_campus": False,
                                "auth_failed": True,
                                "reason": "srun_auth_failed",
                                "ssid": actual_ssid,
                                "error": srun_res.get("error") or f"Portal rejected login on {actual_ssid}",
                            }
                        srun_ok = bool(srun_res.get("ok"))
                out: Dict[str, Any] = {
                    "connected": True,
                    "switched": True,
                    "provisioned": True,
                    "reauthenticated": bool(forget_first),
                    "ssid": actual_ssid,
                    "on_campus": True,
                    "address": last_ip,
                }
                if used_open:
                    out["srun_authenticated"] = srun_ok
                if matched_target:
                    out["targeted"] = True
                    out["targeted_bssid"] = actual_bssid or best.get("bssid") or ""
                return out
            return {
                "connected": False,
                "on_campus": False,
                "reason": "timeout",
                "ssid": best["ssid"],
                "address": last_ip,
                "error": f"Timed out waiting for campus IP on {best['ssid']}",
            }
        finally:
            if pool:
                msg_void(pool, objc.sel_registerName(b"drain"))
    except Exception as exc:
        return {"connected": False, "on_campus": False, "reason": "exception", "error": str(exc)}


def detect_current_campus_ssid(
    candidates: Sequence[str] = DEFAULT_STUDENT_SSIDS,
    *,
    platform: Optional[str] = None,
    run_fn: Callable[[List[str]], tuple[int, str, str]] = _default_run,
) -> str:
    """Return the currently connected XMUM campus SSID ('Student' or 'Student-5G') if any."""
    if run_fn is not _default_run:
        return ""
    cand_map = {str(s or "").strip().lower(): str(s or "").strip() for s in (candidates or []) if str(s or "").strip()}
    if not cand_map:
        return ""
    try:
        from .room_ap import get_current_wifi_info

        info = get_current_wifi_info(platform=platform)
        cur = str((info or {}).get("ssid") or "").strip()
        if cur and cur.lower() in cand_map:
            return cur
    except Exception:
        pass
    return ""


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
    forget_and_reauth: bool = False,
    enterprise_connect_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    provision_profile_fn: Optional[Callable[..., tuple[bool, str]]] = None,
    wlan_delete_fn: Optional[Callable[[str], tuple[bool, str]]] = None,
    wlan_scan_fn: Optional[Callable[..., bool]] = None,
    preferred_ssid: str = "",
    srun_login_fn: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Ensure Windows 10/11 or macOS is connected to XMUM Student Wi-Fi when in campus range.

    Supports:
    - Exact same-network SSID pinning: if already on 'Student', reconnects only to 'Student';
      if already on 'Student-5G', reconnects only to 'Student-5G' (never cross-switching).
    - Open 'Student' Wi-Fi + Srun3000 captive portal auto-login / wrong-student logout+re-login.
    - WPA2-Enterprise (802.1X) 'Student-5G' first-time auto-connect and wrong-student recovery.
    - ``force_refresh=True`` and ``target_bssids`` classroom AP locking with safe fallback.
    """
    plat = platform or sys.platform
    if plat not in ("darwin", "win32"):
        return {"skipped": "unsupported_os"}

    env_map = env if env is not None else os.environ
    env_cands = [s.strip() for s in str(env_map.get("XMUM_WIFI_SSIDS") or "").split(",") if s.strip()]
    all_candidates = env_cands or list(DEFAULT_STUDENT_SSIDS)
    all_cand_lower = {c.lower() for c in all_candidates}

    pref_clean = str(preferred_ssid or "").strip()
    pinned_ssid = ""
    if pref_clean and pref_clean.lower() in all_cand_lower:
        pinned_ssid = pref_clean
    elif run_fn is _default_run:
        pinned_ssid = detect_current_campus_ssid(all_candidates, platform=plat, run_fn=run_fn)

    candidates = [pinned_ssid] if pinned_ssid else list(all_candidates)
    cand_lower = {c.lower() for c in candidates}
    norm_targets = [m for m in (normalize_bssid_str(b) for b in (target_bssids or [])) if m]
    has_creds = bool(str(wifi_username or "").strip() and str(wifi_password or ""))
    active_srun_fn = srun_login_fn or (ensure_srun_portal_login if run_fn is _default_run else None)

    def _maybe_ensure_srun(ssid_now: str, *, force_srun: bool, ip_hint: str = "") -> Optional[Dict[str, Any]]:
        if not has_creds or active_srun_fn is None or not is_open_campus_ssid(ssid_now):
            return None
        try:
            return active_srun_fn(
                wifi_username,
                wifi_password,
                ip=ip_hint,
                force_reauth=force_srun,
                platform=plat,
            )
        except TypeError:
            return active_srun_fn(
                wifi_username,
                wifi_password,
                ip=ip_hint,
                force_reauth=force_srun,
            )

    if not force_refresh and not forget_and_reauth:
        initial_ip = lookup_fn(CAMPUS_HOST)
        if is_campus_ip(initial_ip):
            out_already: Dict[str, Any] = {
                "already_on_campus": True,
                "on_campus": True,
                "address": initial_ip,
            }
            if pinned_ssid:
                out_already["ssid"] = pinned_ssid
            if pinned_ssid and is_open_campus_ssid(pinned_ssid):
                srun_res = _maybe_ensure_srun(pinned_ssid, force_srun=False)
                if isinstance(srun_res, dict):
                    if srun_res.get("auth_failed"):
                        return {
                            "switched": False,
                            "auth_failed": True,
                            "ssid": pinned_ssid,
                            "on_campus": False,
                            "error": srun_res.get("error") or f"Portal rejected login on {pinned_ssid}",
                        }
                    if srun_res.get("ok"):
                        if srun_res.get("srun_authenticated"):
                            out_already["provisioned"] = True
                            out_already["srun_authenticated"] = True
                        if srun_res.get("reauthenticated"):
                            out_already["reauthenticated"] = True
            return out_already

    effective_timeout = timeout_sec if timeout_sec is not None else (18.0 if (force_refresh or forget_and_reauth) else 12.0)

    target_ssid = pinned_ssid or select_student_ssid([], candidates)
    connect_err = ""
    forgotten_profiles: List[str] = []
    provisioned = False
    try:
        if plat == "darwin":
            _, ports_out, _ = run_fn(["networksetup", "-listallhardwareports"])
            dev = parse_macos_wifi_device(ports_out)
            _, pref_out, _ = run_fn(["networksetup", "-listpreferredwirelessnetworks", dev])
            preferred_nets = parse_macos_preferred(pref_out)
            has_saved_campus = any(p.lower() in cand_lower for p in preferred_nets)
            target_ssid = pinned_ssid or select_student_ssid(preferred_nets, candidates)

            pre_iface_ip = _macos_iface_ip(dev, run_fn)
            was_on_campus_iface = bool(pre_iface_ip and is_campus_ip(pre_iface_ip))
            iface_fn = lambda: _macos_iface_ip(dev, run_fn)

            def _run_mac_enterprise(*, forget_first: bool) -> Dict[str, Any]:
                if enterprise_connect_fn is not None:
                    return enterprise_connect_fn(
                        platform="darwin",
                        candidates=candidates,
                        target_bssids=norm_targets,
                        wifi_username=wifi_username,
                        wifi_password=wifi_password,
                        timeout=effective_timeout,
                        forget_first=forget_first,
                        lookup_fn=lookup_fn,
                        run_fn=run_fn,
                        sleep_fn=sleep_fn,
                        iface_ip_fn=iface_fn,
                    )
                return _connect_macos_enterprise(
                    candidates=candidates,
                    wifi_username=wifi_username,
                    wifi_password=wifi_password,
                    timeout=effective_timeout,
                    lookup_fn=lookup_fn,
                    sleep_fn=sleep_fn,
                    iface_ip_fn=iface_fn,
                    target_bssids=norm_targets,
                    forget_first=forget_first,
                    run_fn=run_fn,
                    srun_login_fn=active_srun_fn,
                )

            if forget_and_reauth:
                # On open 'Student' captive-portal Wi-Fi, re-auth via Srun logout->login while keeping
                # the pinned 'Student' network intact (never wiping Student-5G or calling 802.1X EAPOL).
                if pinned_ssid and is_open_campus_ssid(pinned_ssid) and has_creds:
                    if norm_targets:
                        t_open = (
                            targeted_connect_fn(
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
                            if targeted_connect_fn is not None
                            else _connect_macos_bssid(
                                target_bssids=norm_targets,
                                candidates=candidates,
                                wifi_username=wifi_username,
                                wifi_password=wifi_password,
                                timeout=effective_timeout,
                                lookup_fn=lookup_fn,
                                sleep_fn=sleep_fn,
                                iface_ip_fn=iface_fn,
                                run_fn=run_fn,
                                srun_login_fn=active_srun_fn,
                                skip_srun=True,
                            )
                        )
                        if isinstance(t_open, dict) and t_open.get("on_campus"):
                            s_res = _maybe_ensure_srun(pinned_ssid, force_srun=True, ip_hint=iface_fn() or "")
                            if isinstance(s_res, dict) and s_res.get("auth_failed"):
                                return {
                                    "switched": False,
                                    "reauthenticated": False,
                                    "auth_failed": True,
                                    "ssid": pinned_ssid,
                                    "on_campus": False,
                                    "error": s_res.get("error") or f"Portal rejected login on {pinned_ssid}",
                                }
                            srun_ok = bool(isinstance(s_res, dict) and s_res.get("ok"))
                            out_to = dict(t_open)
                            out_to["ssid"] = pinned_ssid
                            out_to["reauthenticated"] = srun_ok
                            out_to["srun_authenticated"] = srun_ok
                            return out_to
                    s_res = _maybe_ensure_srun(pinned_ssid, force_srun=True, ip_hint=pre_iface_ip or "")
                    if isinstance(s_res, dict):
                        if s_res.get("ok"):
                            return {
                                "switched": True,
                                "refreshed": True,
                                "reauthenticated": True,
                                "provisioned": True,
                                "srun_authenticated": True,
                                "ssid": pinned_ssid,
                                "on_campus": True,
                                "address": lookup_fn(CAMPUS_HOST) or s_res.get("ip") or pre_iface_ip or "",
                            }
                        if s_res.get("auth_failed"):
                            return {
                                "switched": False,
                                "reauthenticated": False,
                                "auth_failed": True,
                                "ssid": pinned_ssid,
                                "on_campus": False,
                                "error": s_res.get("error") or f"Portal rejected login on {pinned_ssid}",
                            }

                forgotten_profiles = _forget_macos_campus_networks(
                    dev=dev,
                    preferred_networks=preferred_nets,
                    candidates=candidates,
                    run_fn=run_fn,
                )
                if has_creds:
                    e_res = _run_mac_enterprise(forget_first=True)
                    if isinstance(e_res, dict) and e_res.get("on_campus"):
                        out_e = dict(e_res)
                        out_e.setdefault("switched", True)
                        out_e.setdefault("ssid", target_ssid)
                        out_e["refreshed"] = True
                        out_e["reauthenticated"] = True
                        out_e["forgotten"] = forgotten_profiles
                        return out_e
                    if isinstance(e_res, dict) and e_res.get("reason") == "no_campus_network_visible":
                        return {
                            "switched": False,
                            "reauthenticated": False,
                            "forgotten": forgotten_profiles,
                            "ssid": target_ssid,
                            "on_campus": False,
                            "error": "Campus Wi-Fi not in range",
                        }
                    if isinstance(e_res, dict) and e_res.get("auth_failed"):
                        return {
                            "switched": False,
                            "reauthenticated": False,
                            "auth_failed": True,
                            "forgotten": forgotten_profiles,
                            "ssid": e_res.get("ssid") or target_ssid,
                            "on_campus": False,
                            "error": e_res.get("error") or f"Could not sign into {target_ssid} Wi-Fi",
                        }

            # First-time connect on macOS (no saved Student / Student-5G profile yet): connect directly via CoreWLAN
            if (not forget_and_reauth) and (not has_saved_campus) and has_creds:
                e_res = _run_mac_enterprise(forget_first=False)
                if isinstance(e_res, dict) and e_res.get("on_campus"):
                    out_e = dict(e_res)
                    out_e.setdefault("switched", True)
                    out_e.setdefault("provisioned", True)
                    out_e.setdefault("ssid", target_ssid)
                    if force_refresh:
                        out_e["refreshed"] = True
                    return out_e
                if isinstance(e_res, dict) and e_res.get("reason") == "no_campus_network_visible":
                    return {
                        "switched": False,
                        "ssid": target_ssid,
                        "on_campus": False,
                        "error": "Campus Wi-Fi not in range",
                    }
                if isinstance(e_res, dict) and e_res.get("auth_failed"):
                    return {
                        "switched": False,
                        "auth_failed": True,
                        "ssid": e_res.get("ssid") or target_ssid,
                        "on_campus": False,
                        "error": e_res.get("error") or f"Could not sign into {target_ssid} Wi-Fi",
                    }

            if norm_targets and not forget_and_reauth:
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
                        srun_login_fn=active_srun_fn,
                    )
                if isinstance(t_res, dict) and t_res.get("auth_failed"):
                    return dict(t_res)
                if isinstance(t_res, dict) and t_res.get("on_campus"):
                    res_t = dict(t_res)
                    res_t.setdefault("switched", True)
                    res_t.setdefault("ssid", target_ssid)
                    if force_refresh:
                        res_t["refreshed"] = True
                    return res_t

            # When pinned to a specific campus SSID on real macOS, re-associate directly to that exact
            # SSID via CoreWLAN so power-cycling Wi-Fi never lets Auto-Join jump between Student and Student-5G.
            if pinned_ssid and force_refresh and (not forget_and_reauth) and has_creds and run_fn is _default_run:
                e_pin = _run_mac_enterprise(forget_first=False)
                if isinstance(e_pin, dict) and e_pin.get("auth_failed"):
                    return dict(e_pin)
                if isinstance(e_pin, dict) and e_pin.get("on_campus"):
                    out_pin = dict(e_pin)
                    out_pin.setdefault("switched", True)
                    out_pin["ssid"] = out_pin.get("ssid") or pinned_ssid
                    out_pin["refreshed"] = True
                    return out_pin

            if force_refresh or forget_and_reauth:
                run_fn(["networksetup", "-setairportpower", dev, "off"])
                sleep_fn(0.8)
            run_fn(["networksetup", "-setairportpower", dev, "on"])
            if force_refresh or forget_and_reauth:
                sleep_fn(1.0)

            # On macOS, power-cycling lets airportd Auto-Join run WPA2 Enterprise (802.1X)
            # from Keychain. Calling `networksetup -setairportnetwork` while Auto-Join is
            # connecting disassociates 802.1X and re-associates without EAP credentials.
            skip_auto_join_wait = (not force_refresh and not forget_and_reauth) and (
                pre_iface_ip is None or (bool(pre_iface_ip) and not is_campus_ip(pre_iface_ip))
            )
            if not skip_auto_join_wait:
                auto_wait = effective_timeout if was_on_campus_iface else min(7.0, effective_timeout * 0.5)
                ok, last_ip, wrong_net = _wait_for_campus_network(
                    timeout=auto_wait,
                    lookup_fn=lookup_fn,
                    sleep_fn=sleep_fn,
                    iface_ip_fn=iface_fn,
                    abort_on_non_campus_ip=True,
                )
                if ok:
                    res: Dict[str, Any] = {"switched": True, "ssid": target_ssid, "on_campus": True, "address": last_ip}
                    if force_refresh or forget_and_reauth:
                        res["refreshed"] = True
                    if forget_and_reauth:
                        res["reauthenticated"] = True
                        res["forgotten"] = forgotten_profiles
                    if is_open_campus_ssid(target_ssid):
                        s_res = _maybe_ensure_srun(target_ssid, force_srun=bool(forget_and_reauth), ip_hint=iface_fn() or "")
                        if isinstance(s_res, dict) and s_res.get("auth_failed"):
                            return {
                                "switched": False,
                                "on_campus": False,
                                "auth_failed": True,
                                "reason": "srun_auth_failed",
                                "ssid": target_ssid,
                                "error": s_res.get("error") or f"Portal rejected login on {target_ssid}",
                            }
                        if isinstance(s_res, dict) and s_res.get("ok"):
                            res["srun_authenticated"] = True
                    return res
                if was_on_campus_iface and not wrong_net:
                    if has_creds:
                        e_fb = _run_mac_enterprise(forget_first=forget_and_reauth)
                        if isinstance(e_fb, dict) and e_fb.get("auth_failed"):
                            return dict(e_fb)
                        if isinstance(e_fb, dict) and e_fb.get("on_campus"):
                            out_fb = dict(e_fb)
                            out_fb.setdefault("switched", True)
                            out_fb.setdefault("ssid", target_ssid)
                            out_fb["refreshed"] = True
                            if forget_and_reauth:
                                out_fb["reauthenticated"] = True
                                out_fb["forgotten"] = forgotten_profiles
                            return out_fb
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
                if has_creds and not forget_and_reauth:
                    e_fb = _run_mac_enterprise(forget_first=False)
                    if isinstance(e_fb, dict) and e_fb.get("auth_failed"):
                        return dict(e_fb)
                    if isinstance(e_fb, dict) and e_fb.get("on_campus"):
                        out_fb = dict(e_fb)
                        out_fb.setdefault("switched", True)
                        out_fb.setdefault("ssid", target_ssid)
                        if force_refresh:
                            out_fb["refreshed"] = True
                        return out_fb
                if not force_refresh and not forget_and_reauth:
                    return {"switched": False, "ssid": target_ssid, "on_campus": False, "error": connect_err}
            poll_iface_fn: Optional[Callable[[], Optional[str]]] = iface_fn
        else:
            _, prof_out, _ = run_fn(["netsh", "wlan", "show", "profiles"])
            saved_profiles = parse_windows_profiles(prof_out)
            has_saved_campus = any(p.lower() in cand_lower for p in saved_profiles)
            target_ssid = pinned_ssid or select_student_ssid(saved_profiles, candidates)

            def _scan_windows_visible() -> List[Dict[str, Any]]:
                rc_s, scan_out, _ = run_fn(["netsh", "wlan", "show", "networks", "mode=bssid"])
                visible = parse_windows_bssid_scan(scan_out, candidates=candidates) if (rc_s == 0 and scan_out) else []
                if not visible:
                    scanner = wlan_scan_fn
                    if scanner is None and sys.platform == "win32" and run_fn is _default_run and provision_profile_fn is None:
                        scanner = _wlanapi_trigger_scan
                    if scanner is not None and scanner(sleep_fn=sleep_fn):
                        rc_s2, scan_out2, _ = run_fn(["netsh", "wlan", "show", "networks", "mode=bssid"])
                        visible = parse_windows_bssid_scan(scan_out2, candidates=candidates) if (rc_s2 == 0 and scan_out2) else []
                return visible

            def _pick_visible_windows_ssid(*, allow_fallback_ssid: bool) -> Optional[str]:
                visible = _scan_windows_visible()
                if visible:
                    if norm_targets:
                        t_hits = select_best_visible_room_ap(visible, norm_targets, candidates=candidates)
                        if t_hits:
                            return t_hits[0]["ssid"]
                    all_hits = select_best_visible_campus_aps(visible, candidates=candidates)
                    if all_hits:
                        return all_hits[0]["ssid"]
                if allow_fallback_ssid and target_ssid:
                    return target_ssid
                return None

            def _provision_windows_campus(*, allow_fallback_ssid: bool) -> tuple[Optional[str], str]:
                chosen = _pick_visible_windows_ssid(allow_fallback_ssid=allow_fallback_ssid)
                if not chosen:
                    return None, "Campus Wi-Fi not in range"

                provisioner = provision_profile_fn
                if provisioner is None:
                    if sys.platform != "win32" or run_fn is not _default_run:
                        return None, "wlanapi_unavailable"
                    provisioner = _wlanapi_provision_profile
                ok_prov, prov_err = provisioner(chosen, wifi_username, wifi_password)
                if not ok_prov:
                    return None, prov_err or f"Could not provision Wi-Fi profile for {chosen}"
                return chosen, ""

            if forget_and_reauth and pinned_ssid and is_open_campus_ssid(pinned_ssid) and has_creds:
                # On Windows open 'Student' captive-portal Wi-Fi, re-authenticate directly on Srun
                # without deleting Student-5G profiles or switching SSIDs.
                if norm_targets:
                    t_open_w = (
                        targeted_connect_fn(
                            platform="win32",
                            target_bssids=norm_targets,
                            saved_profiles=saved_profiles,
                            candidates=candidates,
                            timeout=effective_timeout,
                            lookup_fn=lookup_fn,
                            run_fn=run_fn,
                            sleep_fn=sleep_fn,
                        )
                        if targeted_connect_fn is not None
                        else _connect_windows_bssid(
                            target_bssids=norm_targets,
                            saved_profiles=saved_profiles,
                            candidates=candidates,
                            timeout=effective_timeout,
                            lookup_fn=lookup_fn,
                            run_fn=run_fn,
                            sleep_fn=sleep_fn,
                            wlan_scan_fn=wlan_scan_fn,
                        )
                    )
                    if isinstance(t_open_w, dict) and t_open_w.get("on_campus"):
                        s_res = _maybe_ensure_srun(pinned_ssid, force_srun=True)
                        if isinstance(s_res, dict) and s_res.get("auth_failed"):
                            return {
                                "switched": False,
                                "reauthenticated": False,
                                "auth_failed": True,
                                "ssid": pinned_ssid,
                                "on_campus": False,
                                "error": s_res.get("error") or f"Portal rejected login on {pinned_ssid}",
                            }
                        srun_ok = bool(isinstance(s_res, dict) and s_res.get("ok"))
                        out_tow = dict(t_open_w)
                        out_tow["ssid"] = pinned_ssid
                        out_tow["reauthenticated"] = srun_ok
                        out_tow["srun_authenticated"] = srun_ok
                        return out_tow
                s_res = _maybe_ensure_srun(pinned_ssid, force_srun=True)
                if isinstance(s_res, dict):
                    if s_res.get("ok"):
                        return {
                            "switched": True,
                            "refreshed": True,
                            "reauthenticated": True,
                            "provisioned": True,
                            "srun_authenticated": True,
                            "ssid": pinned_ssid,
                            "on_campus": True,
                            "address": lookup_fn(CAMPUS_HOST) or s_res.get("ip") or "",
                        }
                    if s_res.get("auth_failed"):
                        return {
                            "switched": False,
                            "reauthenticated": False,
                            "auth_failed": True,
                            "ssid": pinned_ssid,
                            "on_campus": False,
                            "error": s_res.get("error") or f"Portal rejected login on {pinned_ssid}",
                        }

            if forget_and_reauth:
                forgotten_profiles = _forget_windows_campus_profiles(
                    saved_profiles=saved_profiles,
                    candidates=candidates,
                    run_fn=run_fn,
                    wlan_delete_fn=wlan_delete_fn,
                )
                sleep_fn(0.8)
                saved_profiles = [p for p in saved_profiles if p.lower() not in cand_lower]
                has_saved_campus = False

            if has_creds and (forget_and_reauth or not has_saved_campus):
                chosen_ssid, prov_err = _provision_windows_campus(allow_fallback_ssid=forget_and_reauth)
                if chosen_ssid:
                    target_ssid = chosen_ssid
                    saved_profiles = [chosen_ssid] + [p for p in saved_profiles if p.lower() != chosen_ssid.lower()]
                    provisioned = True
                elif prov_err and prov_err != "wlanapi_unavailable":
                    fail_res: Dict[str, Any] = {
                        "switched": False,
                        "ssid": target_ssid,
                        "on_campus": False,
                        "error": prov_err,
                    }
                    if forget_and_reauth:
                        fail_res["reauthenticated"] = False
                        fail_res["forgotten"] = forgotten_profiles
                    return fail_res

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
                        wlan_scan_fn=wlan_scan_fn,
                    )
                if isinstance(t_res, dict) and t_res.get("on_campus"):
                    res_t = dict(t_res)
                    res_t.setdefault("switched", True)
                    res_t.setdefault("ssid", target_ssid)
                    if force_refresh or forget_and_reauth:
                        res_t["refreshed"] = True
                    if provisioned:
                        res_t["provisioned"] = True
                    if forget_and_reauth:
                        res_t["reauthenticated"] = True
                        res_t["forgotten"] = forgotten_profiles
                    if is_open_campus_ssid(str(res_t.get("ssid") or target_ssid)):
                        cur_ssid_t = str(res_t.get("ssid") or target_ssid)
                        s_res = _maybe_ensure_srun(cur_ssid_t, force_srun=bool(forget_and_reauth))
                        if isinstance(s_res, dict) and s_res.get("auth_failed"):
                            return {
                                "switched": False,
                                "on_campus": False,
                                "auth_failed": True,
                                "reason": "srun_auth_failed",
                                "ssid": cur_ssid_t,
                                "error": s_res.get("error") or f"Portal rejected login on {cur_ssid_t}",
                            }
                        if isinstance(s_res, dict) and s_res.get("ok"):
                            res_t["srun_authenticated"] = True
                    return res_t

            if force_refresh and not forget_and_reauth:
                run_fn(["netsh", "wlan", "disconnect"])
                sleep_fn(0.8)
            rc, out, err = run_fn(["netsh", "wlan", "connect", f"name={target_ssid}"])
            if rc != 0:
                connect_err = (err or out).strip() or f"Could not connect to {target_ssid}"
                if has_creds and not provisioned:
                    # Existing saved profile failed: if campus Wi-Fi is visible, forget & re-provision once
                    visible_ssid = _pick_visible_windows_ssid(allow_fallback_ssid=False)
                    provisioner = provision_profile_fn or (
                        _wlanapi_provision_profile if (sys.platform == "win32" and run_fn is _default_run) else None
                    )
                    if visible_ssid and provisioner is not None:
                        forgotten_profiles = _forget_windows_campus_profiles(
                            saved_profiles=saved_profiles,
                            candidates=candidates,
                            run_fn=run_fn,
                            wlan_delete_fn=wlan_delete_fn,
                        )
                        sleep_fn(0.4)
                        ok_p2, _ = provisioner(visible_ssid, wifi_username, wifi_password)
                        if ok_p2:
                            target_ssid = visible_ssid
                            provisioned = True
                            connect_err = ""
                            rc, out, err = run_fn(["netsh", "wlan", "connect", f"name={target_ssid}"])
                            if rc != 0:
                                connect_err = (err or out).strip() or f"Could not connect to {target_ssid}"
                if connect_err and not force_refresh and not forget_and_reauth:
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
            if force_refresh or forget_and_reauth:
                res["refreshed"] = True
            if provisioned:
                res["provisioned"] = True
            if forget_and_reauth:
                res["reauthenticated"] = True
                res["forgotten"] = forgotten_profiles
            if is_open_campus_ssid(target_ssid):
                ip_now = (poll_iface_fn() or "") if poll_iface_fn is not None else ""
                s_res = _maybe_ensure_srun(target_ssid, force_srun=bool(forget_and_reauth), ip_hint=ip_now)
                if isinstance(s_res, dict):
                    if s_res.get("auth_failed"):
                        return {
                            "switched": False,
                            "auth_failed": True,
                            "ssid": target_ssid,
                            "on_campus": False,
                            "error": s_res.get("error") or f"Portal rejected login on {target_ssid}",
                        }
                    if s_res.get("ok"):
                        res["srun_authenticated"] = True
            return res

        # Final fallback if existing saved profile timed out (e.g. missing/stale 802.1X credentials)
        if plat == "darwin" and has_creds and not forget_and_reauth:
            e_fb = _run_mac_enterprise(forget_first=False)
            if isinstance(e_fb, dict) and e_fb.get("auth_failed"):
                return dict(e_fb)
            if isinstance(e_fb, dict) and e_fb.get("on_campus"):
                out_fb = dict(e_fb)
                out_fb.setdefault("switched", True)
                out_fb.setdefault("ssid", target_ssid)
                if force_refresh:
                    out_fb["refreshed"] = True
                return out_fb
        elif plat == "win32" and has_creds and not provisioned and not forget_and_reauth:
            visible_ssid = _pick_visible_windows_ssid(allow_fallback_ssid=False)
            provisioner = provision_profile_fn or (
                _wlanapi_provision_profile if (sys.platform == "win32" and run_fn is _default_run) else None
            )
            if visible_ssid and provisioner is not None:
                forgotten_profiles = _forget_windows_campus_profiles(
                    saved_profiles=saved_profiles,
                    candidates=candidates,
                    run_fn=run_fn,
                    wlan_delete_fn=wlan_delete_fn,
                )
                sleep_fn(0.4)
                ok_p2, _ = provisioner(visible_ssid, wifi_username, wifi_password)
                if ok_p2:
                    target_ssid = visible_ssid
                    provisioned = True
                    rc2, _, _ = run_fn(["netsh", "wlan", "connect", f"name={target_ssid}"])
                    if rc2 == 0:
                        ok2, last_ip2, _ = _wait_for_campus_network(
                            timeout=effective_timeout,
                            lookup_fn=lookup_fn,
                            sleep_fn=sleep_fn,
                            iface_ip_fn=None,
                        )
                        if ok2:
                            res_fb: Dict[str, Any] = {
                                "switched": True,
                                "ssid": target_ssid,
                                "on_campus": True,
                                "address": last_ip2,
                                "provisioned": True,
                            }
                            if force_refresh:
                                res_fb["refreshed"] = True
                            if forgotten_profiles:
                                res_fb["reauthenticated"] = True
                                res_fb["forgotten"] = forgotten_profiles
                            if is_open_campus_ssid(target_ssid):
                                s_res = _maybe_ensure_srun(target_ssid, force_srun=False)
                                if isinstance(s_res, dict) and s_res.get("auth_failed"):
                                    return {
                                        "switched": False,
                                        "on_campus": False,
                                        "auth_failed": True,
                                        "reason": "srun_auth_failed",
                                        "ssid": target_ssid,
                                        "error": s_res.get("error") or f"Portal rejected login on {target_ssid}",
                                    }
                                if isinstance(s_res, dict) and s_res.get("ok"):
                                    res_fb["srun_authenticated"] = True
                            return res_fb

        if connect_err:
            err_out: Dict[str, Any] = {
                "switched": False,
                "refreshed": bool(force_refresh or forget_and_reauth),
                "ssid": target_ssid,
                "on_campus": False,
                "error": connect_err,
            }
            if forget_and_reauth:
                err_out["reauthenticated"] = False
                err_out["forgotten"] = forgotten_profiles
            return err_out
        out_res: Dict[str, Any] = {"switched": True, "ssid": target_ssid, "on_campus": False, "address": last_ip}
        if force_refresh or forget_and_reauth:
            out_res["refreshed"] = True
        if provisioned:
            out_res["provisioned"] = True
        if forget_and_reauth:
            out_res["reauthenticated"] = False
            out_res["forgotten"] = forgotten_profiles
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

    from .client import select_open_classes

    open_classes = select_open_classes(classes)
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

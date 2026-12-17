"""Local + optional Community VPS Room-AP BSSID helpers (anonymous roomName + MAC only)."""
from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import __version__
from .client import build_ssl_context
from .wifi import is_campus_ip, parse_macos_wifi_device

DEFAULT_REGISTRY_URL = "https://xmum-ap.149-118-48-80.sslip.io"

_ROOM_RE = re.compile(r"^[A-Z0-9#._/\- ]{2,40}$")
_HEX_MAC_RE = re.compile(r"^[0-9a-f]{12}$")
_FORBIDDEN_MACS = {"00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"}
_WIN_BAND_RE = re.compile(r"^(?:(?:2\.4|5|6)\s*ghz|802\.11[a-z0-9/]+)$", re.I)
_WIN_META_KEYS = frozenset({
    "description",
    "name",
    "profile",
    "guid",
    "physical address",
    "state",
    "authentication",
    "cipher",
    "connection mode",
    "hosted network status",
    "network type",
})
_AP_CACHE_LOCK = threading.RLock()
_INSTALL_STATE_LOCK = threading.RLock()


def _is_campus_ssid_str(ssid: str) -> bool:
    low = str(ssid or "").strip().lower()
    return low in ("student", "student-5g", "student 5g") or low.startswith(("student-", "student "))


def _atomic_write_json(target: Path, data: Any, *, platform: Optional[str] = None) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
        if (platform or sys.platform) != "win32":
            try:
                os.chmod(tmp_path, 0o600)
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


def bssid_physical_ap_base(raw: Any) -> str:
    """Return the 32-MAC physical AP hardware block base (`last_byte & 0xE0`) for dual-band enterprise APs.

    XMUM's dual-band ceiling APs allocate 32 contiguous virtual BSSIDs per physical unit
    (e.g. `bc:62:0e:09:fe:41` 2.4 GHz Student and `bc:62:0e:09:fe:55` 5 GHz Student share `bc:62:0e:09:fe:40`).
    """
    mac = normalize_bssid(raw)
    if not mac:
        return ""
    parts = mac.split(":")
    base_octet = int(parts[5], 16) & 0xE0
    return f"{':'.join(parts[:5])}:{base_octet:02x}"


def is_same_physical_ap(bssid_a: Any, bssid_b: Any) -> bool:
    """Return True if two BSSIDs belong to the same physical dual-band AP hardware block."""
    base_a = bssid_physical_ap_base(bssid_a)
    if not base_a:
        return False
    return base_a == bssid_physical_ap_base(bssid_b)


def parse_windows_wifi_interface(stdout: str) -> Dict[str, Any]:
    """Parse `netsh wlan show interfaces` output for SSID, AP BSSID, Band, and Signal %."""
    ssid = ""
    bssid = ""
    band = ""
    signal_pct: Optional[int] = None
    band_explicit = False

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
        elif k == "band":
            band = v
            band_explicit = True
        elif k == "radio type" and not band_explicit:
            band = v
        elif k == "signal" and signal_pct is None:
            m = re.search(r"(\d+)\s*%", v)
            if m:
                signal_pct = max(0, min(100, int(m.group(1))))
        elif k not in _WIN_META_KEYS:
            # Locale-agnostic fallback for non-English Windows netsh output (e.g. zh-CN)
            if signal_pct is None:
                m_pct = re.fullmatch(r"(\d{1,3})\s*%", v)
                if m_pct:
                    signal_pct = max(0, min(100, int(m_pct.group(1))))
            if not band and _WIN_BAND_RE.match(v):
                band = v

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


def rssi_dbm_to_signal_pct(rssi_dbm: Any) -> Optional[int]:
    """Convert Wi-Fi RSSI in dBm (negative) to a 0-100% signal strength estimate."""
    if rssi_dbm is None or str(rssi_dbm).strip() == "":
        return None
    try:
        dbm = float(rssi_dbm)
    except (TypeError, ValueError):
        return None
    if dbm >= 0 or dbm < -120:
        return None
    return max(0, min(100, int(round(2.0 * (dbm + 100.0)))))


def default_ap_hud_flag_path(platform: Optional[str] = None) -> Path:
    plat = platform or sys.platform
    if plat == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "XMUM-Attendance" / "ap_hud.enabled"
    return Path.home() / ".xmum-attendance-ap-hud"


def is_ap_hud_enabled(
    *,
    cli_flag: bool = False,
    env: Optional[Dict[str, str]] = None,
    flag_path: Optional[Path] = None,
    platform: Optional[str] = None,
) -> bool:
    """Return True only when private local live AP HUD is explicitly opted in on this device."""
    if cli_flag:
        return True
    env_map = env if env is not None else os.environ
    raw = str(env_map.get("XMUM_AP_HUD") or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    target = flag_path or default_ap_hud_flag_path(platform=platform)
    try:
        return target.is_file()
    except Exception:
        return False


_COREWLAN_CTX: Optional[Dict[str, Any]] = None
_MACOS_WIFI_DEV_CACHE: str = ""


def _get_corewlan_ctx() -> Optional[Dict[str, Any]]:
    global _COREWLAN_CTX
    if _COREWLAN_CTX is not None:
        return _COREWLAN_CTX
    objc = ctypes.cdll.LoadLibrary("/usr/lib/libobjc.A.dylib")
    ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreWLAN.framework/CoreWLAN")
    objc.objc_getClass.restype = ctypes.c_void_p
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]

    cls_client = objc.objc_getClass(b"CWWiFiClient")
    if not cls_client:
        return None
    _COREWLAN_CTX = {
        "cls_client": cls_client,
        "cls_pool": objc.objc_getClass(b"NSAutoreleasePool"),
        "msg_obj": ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc)),
        "msg_int": ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc)),
        "msg_dbl": ctypes.CFUNCTYPE(ctypes.c_double, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc)),
        "msg_cstr": ctypes.CFUNCTYPE(ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc)),
        "msg_void": ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc)),
        "sel_alloc": objc.sel_registerName(b"alloc"),
        "sel_init": objc.sel_registerName(b"init"),
        "sel_drain": objc.sel_registerName(b"drain"),
        "sel_utf8": objc.sel_registerName(b"UTF8String"),
        "sel_shared": objc.sel_registerName(b"sharedWiFiClient"),
        "sel_iface": objc.sel_registerName(b"interface"),
        "sel_rssi": objc.sel_registerName(b"rssiValue"),
        "sel_noise": objc.sel_registerName(b"noiseMeasurement"),
        "sel_tx": objc.sel_registerName(b"transmitRate"),
        "sel_ssid": objc.sel_registerName(b"ssid"),
        "sel_bssid": objc.sel_registerName(b"bssid"),
        "sel_chan": objc.sel_registerName(b"wlanChannel"),
        "sel_cnum": objc.sel_registerName(b"channelNumber"),
        "sel_cband": objc.sel_registerName(b"channelBand"),
    }
    return _COREWLAN_CTX


def get_macos_corewlan_info() -> Dict[str, Any]:
    """Read live macOS Wi-Fi RSSI, noise, band, channel, tx rate, and (when permitted) SSID/BSSID via CoreWLAN."""
    if sys.platform != "darwin":
        return {}
    pool = None
    ctx = None
    try:
        ctx = _get_corewlan_ctx()
        if not ctx:
            return {}
        msg_obj = ctx["msg_obj"]
        msg_int = ctx["msg_int"]
        msg_dbl = ctx["msg_dbl"]
        msg_cstr = ctx["msg_cstr"]
        if ctx.get("cls_pool"):
            pool = msg_obj(msg_obj(ctx["cls_pool"], ctx["sel_alloc"]), ctx["sel_init"])

        def _nsstr(ptr: Any) -> str:
            if not ptr:
                return ""
            raw = msg_cstr(ptr, ctx["sel_utf8"])
            return raw.decode("utf-8", errors="ignore").strip() if raw else ""

        client = msg_obj(ctx["cls_client"], ctx["sel_shared"])
        iface = msg_obj(client, ctx["sel_iface"]) if client else None
        if not iface:
            return {}

        rssi_raw = int(msg_int(iface, ctx["sel_rssi"]))
        noise_raw = int(msg_int(iface, ctx["sel_noise"]))
        tx_raw = float(msg_dbl(iface, ctx["sel_tx"]))
        ssid = _nsstr(msg_obj(iface, ctx["sel_ssid"]))
        bssid = normalize_bssid(_nsstr(msg_obj(iface, ctx["sel_bssid"])))

        ch_num: Optional[int] = None
        band = ""
        ch_obj = msg_obj(iface, ctx["sel_chan"])
        if ch_obj:
            c_val = int(msg_int(ch_obj, ctx["sel_cnum"]))
            b_val = int(msg_int(ch_obj, ctx["sel_cband"]))
            if c_val > 0:
                ch_num = c_val
            band = {1: "2.4 GHz", 2: "5 GHz", 3: "6 GHz"}.get(b_val, "")
            if not band and ch_num is not None:
                band = "2.4 GHz" if ch_num <= 14 else "5 GHz"

        rssi_dbm = rssi_raw if -120 <= rssi_raw < 0 else None
        noise_dbm = noise_raw if -120 <= noise_raw < 0 else None
        snr_db = (rssi_dbm - noise_dbm) if (rssi_dbm is not None and noise_dbm is not None) else None
        signal_pct = rssi_dbm_to_signal_pct(rssi_dbm)
        tx_mbps = int(round(tx_raw)) if tx_raw > 0 else None

        return {
            "ssid": ssid,
            "bssid": bssid,
            "band": band,
            "channel": ch_num,
            "rssi_dbm": rssi_dbm,
            "noise_dbm": noise_dbm,
            "snr_db": snr_db,
            "signal_pct": signal_pct,
            "tx_mbps": tx_mbps,
            "redacted": not bool(bssid),
        }
    except Exception:
        return {}
    finally:
        if pool and ctx:
            try:
                ctx["msg_void"](pool, ctx["sel_drain"])
            except Exception:
                pass


_LOCATION_MGR_REF: List[Any] = []


def request_macos_location_access() -> bool:
    """Ask macOS for When-In-Use Location access only if not yet decided (preserves existing grants)."""
    if sys.platform != "darwin":
        return False
    pool = None
    msg_void = None
    objc = None
    try:
        objc = ctypes.cdll.LoadLibrary("/usr/lib/libobjc.A.dylib")
        ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreLocation.framework/CoreLocation")
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        msg_obj = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_int = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_void = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))

        cls_pool = objc.objc_getClass(b"NSAutoreleasePool")
        if cls_pool:
            pool = msg_obj(msg_obj(cls_pool, objc.sel_registerName(b"alloc")), objc.sel_registerName(b"init"))

        cls_mgr = objc.objc_getClass(b"CLLocationManager")
        if not cls_mgr:
            return False
        mgr = msg_obj(msg_obj(cls_mgr, objc.sel_registerName(b"alloc")), objc.sel_registerName(b"init"))
        if not mgr:
            return False
        # kCLAuthorizationStatusNotDetermined = 0; skip prompting when already authorized/denied
        status = int(msg_int(mgr, objc.sel_registerName(b"authorizationStatus")))
        if status != 0:
            msg_void(mgr, objc.sel_registerName(b"release"))
            return status in (3, 4)
        _LOCATION_MGR_REF.append(mgr)
        msg_void(mgr, objc.sel_registerName(b"requestWhenInUseAuthorization"))
        return True
    except Exception:
        return False
    finally:
        if pool and msg_void and objc:
            try:
                msg_void(pool, objc.sel_registerName(b"drain"))
            except Exception:
                pass


class MacOSWifiObserver:
    """Zero-poll event-driven macOS Wi-Fi change observer backed by SCDynamicStore + CFRunLoop."""

    _PATTERNS = (
        b"State:/Network/Interface/.*/AirPort",
        b"State:/Network/Global/IPv4",
    )

    def __init__(self, on_change: Callable[[], None]) -> None:
        self._on_change = on_change
        self._stop_evt = threading.Event()
        self._ready_evt = threading.Event()
        self._started_ok = False
        self._cf: Any = None
        self._rl: Any = None
        self._rl_lock = threading.Lock()
        self._cb: Any = None
        self._thread: Optional[threading.Thread] = None

    def start(self, timeout: float = 1.5) -> bool:
        if sys.platform != "darwin":
            return False
        if self._thread is not None and self._thread.is_alive():
            return self._started_ok
        self._stop_evt.clear()
        self._ready_evt.clear()
        self._started_ok = False
        self._thread = threading.Thread(target=self._run, name="macos-wifi-observer", daemon=True)
        self._thread.start()
        self._ready_evt.wait(timeout=timeout)
        return self._started_ok

    def stop(self, timeout: float = 1.0) -> None:
        self._stop_evt.set()
        with self._rl_lock:
            cf = self._cf
            rl = self._rl
            if cf is not None and rl:
                try:
                    cf.CFRunLoopStop(rl)
                except Exception:
                    pass
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=timeout)

    def _run(self) -> None:
        cf = None
        sc = None
        store = None
        source = None
        rl = None
        cf_strings: List[Any] = []
        patterns_arr = None
        name_str = None
        mode_val = None
        try:
            cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            sc = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/SystemConfiguration.framework/SystemConfiguration")

            cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
            cf.CFStringCreateWithCString.restype = ctypes.c_void_p
            cf.CFArrayCreate.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.c_long, ctypes.c_void_p]
            cf.CFArrayCreate.restype = ctypes.c_void_p
            cf.CFRelease.argtypes = [ctypes.c_void_p]
            cf.CFRelease.restype = None
            cf.CFRetain.argtypes = [ctypes.c_void_p]
            cf.CFRetain.restype = ctypes.c_void_p
            cf.CFRunLoopGetCurrent.argtypes = []
            cf.CFRunLoopGetCurrent.restype = ctypes.c_void_p
            cf.CFRunLoopAddSource.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
            cf.CFRunLoopAddSource.restype = None
            cf.CFRunLoopRemoveSource.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
            cf.CFRunLoopRemoveSource.restype = None
            cf.CFRunLoopRun.argtypes = []
            cf.CFRunLoopRun.restype = None
            cf.CFRunLoopRunInMode.argtypes = [ctypes.c_void_p, ctypes.c_double, ctypes.c_bool]
            cf.CFRunLoopRunInMode.restype = ctypes.c_int32
            cf.CFRunLoopStop.argtypes = [ctypes.c_void_p]
            cf.CFRunLoopStop.restype = None

            cb_type = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
            sc.SCDynamicStoreCreate.argtypes = [ctypes.c_void_p, ctypes.c_void_p, cb_type, ctypes.c_void_p]
            sc.SCDynamicStoreCreate.restype = ctypes.c_void_p
            sc.SCDynamicStoreSetNotificationKeys.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
            sc.SCDynamicStoreSetNotificationKeys.restype = ctypes.c_bool
            sc.SCDynamicStoreCreateRunLoopSource.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long]
            sc.SCDynamicStoreCreateRunLoopSource.restype = ctypes.c_void_p

            def _on_store_event(_store: Any, _keys: Any, _info: Any) -> None:
                if self._stop_evt.is_set():
                    return
                try:
                    self._on_change()
                except Exception:
                    pass

            self._cb = cb_type(_on_store_event)
            k_utf8 = 0x08000100
            name_str = cf.CFStringCreateWithCString(None, b"com.xmum.attendance.wifi", k_utf8)
            store = sc.SCDynamicStoreCreate(None, name_str, self._cb, None)
            if not store:
                self._ready_evt.set()
                return

            for pat in self._PATTERNS:
                s_ptr = cf.CFStringCreateWithCString(None, pat, k_utf8)
                if s_ptr:
                    cf_strings.append(s_ptr)
            arr_vals = (ctypes.c_void_p * len(cf_strings))(*cf_strings)
            arr_cbs = ctypes.c_void_p.in_dll(cf, "kCFTypeArrayCallBacks")
            patterns_arr = cf.CFArrayCreate(None, arr_vals, len(cf_strings), ctypes.byref(arr_cbs))
            if not patterns_arr or not sc.SCDynamicStoreSetNotificationKeys(store, None, patterns_arr):
                self._ready_evt.set()
                return

            source = sc.SCDynamicStoreCreateRunLoopSource(None, store, 0)
            if not source:
                self._ready_evt.set()
                return

            mode_val = ctypes.c_void_p.in_dll(cf, "kCFRunLoopDefaultMode").value
            rl = cf.CFRunLoopGetCurrent()
            if not rl or not mode_val:
                self._ready_evt.set()
                return
            cf.CFRetain(rl)
            cf.CFRunLoopAddSource(rl, source, mode_val)

            with self._rl_lock:
                self._cf = cf
                self._rl = rl
            self._started_ok = True
            self._ready_evt.set()

            while not self._stop_evt.is_set():
                cf.CFRunLoopRunInMode(mode_val, 1.0, False)
        except Exception:
            self._started_ok = False
            self._ready_evt.set()
        finally:
            with self._rl_lock:
                self._rl = None
                self._cf = None
            if cf is not None:
                try:
                    if rl and source and mode_val:
                        cf.CFRunLoopRemoveSource(rl, source, mode_val)
                except Exception:
                    pass
                for ptr in (source, store, patterns_arr, name_str, rl, *cf_strings):
                    if ptr:
                        try:
                            cf.CFRelease(ptr)
                        except Exception:
                            pass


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
            global _MACOS_WIFI_DEV_CACHE
            cw: Dict[str, Any] = get_macos_corewlan_info() if (run_fn is _default_run and sys.platform == "darwin") else {}
            if cw.get("bssid"):
                return cw
            if run_fn is _default_run and _MACOS_WIFI_DEV_CACHE:
                dev = _MACOS_WIFI_DEV_CACHE
            else:
                _, ports_out, _ = run_fn(["networksetup", "-listallhardwareports"])
                dev = parse_macos_wifi_device(ports_out)
                if run_fn is _default_run and dev:
                    _MACOS_WIFI_DEV_CACHE = dev
            rc, sum_out, _ = run_fn(["ipconfig", "getsummary", dev])
            parsed = parse_macos_wifi_summary(sum_out) if rc == 0 else {}
            if cw:
                merged = dict(cw)
                if parsed.get("ssid") and not merged.get("ssid"):
                    merged["ssid"] = parsed["ssid"]
                if parsed.get("bssid") and not merged.get("bssid"):
                    merged["bssid"] = parsed["bssid"]
                    merged["redacted"] = False
                return merged
            if parsed:
                return parsed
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
    with _AP_CACHE_LOCK:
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
    with _AP_CACHE_LOCK:
        return _atomic_write_json(target, data, platform=platform)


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

    with _AP_CACHE_LOCK:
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
    if ssid and not _is_campus_ssid_str(ssid):
        return {"recorded_local": False, "synced": False, "reason": "off_campus_ssid"}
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


def _sort_room_ap_entries(entries: List[Dict[str, Any]]) -> List[str]:
    """Return deduplicated normalized BSSIDs ordered by highest seenCount then maxSignalPct."""
    best: Dict[str, tuple[int, int]] = {}
    for item in entries or []:
        mac = normalize_bssid(item.get("bssid"))
        if not mac:
            continue
        seen = int(item.get("seenCount") or 1)
        sig_raw = item.get("maxSignalPct")
        sig = int(sig_raw) if isinstance(sig_raw, (int, float)) else 0
        prev = best.get(mac)
        if prev is None or (seen, sig) > prev:
            best[mac] = (seen, sig)
    return [mac for mac, _ in sorted(best.items(), key=lambda kv: (-kv[1][0], -kv[1][1], kv[0]))]


def find_room_for_bssid(
    bssid: Any,
    *,
    cache_path: Optional[Path] = None,
    platform: Optional[str] = None,
    remote: bool = False,
    registry_url: Optional[str] = None,
    fetch_fn: Optional[Callable[[str, float], Any]] = None,
) -> str:
    """Reverse lookup: room for a BSSID from the local cache, then (remote=True) the VPS registry."""
    mac = normalize_bssid(bssid)
    if not mac:
        return ""
    try:
        cache = load_local_ap_cache(cache_path=cache_path, platform=platform)
    except Exception:
        return ""
    best_room, best_seen = "", -1
    for room, entries in cache.items():
        for item in entries or []:
            if normalize_bssid(item.get("bssid")) == mac:
                seen = int(item.get("seenCount") or 1)
                if seen > best_seen:
                    best_room, best_seen = str(room), seen
    if not best_room:
        mac_base = bssid_physical_ap_base(mac)
        if mac_base:
            for room, entries in cache.items():
                for item in entries or []:
                    if bssid_physical_ap_base(item.get("bssid")) == mac_base:
                        seen = int(item.get("seenCount") or 1)
                        if seen > best_seen:
                            best_room, best_seen = str(room), seen
    if best_room or not remote:
        return best_room
    return _remote_room_for_bssid(mac, registry_url=registry_url, fetch_fn=fetch_fn)


_REMOTE_ROOM_CACHE: Dict[str, tuple[float, str]] = {}


def _remote_room_for_bssid(
    mac: str,
    *,
    registry_url: Optional[str] = None,
    fetch_fn: Optional[Callable[[str, float], Any]] = None,
    ttl: float = 600.0,
) -> str:
    """Ask the community registry which room a BSSID belongs to (cached in memory, 10 min)."""
    now = time.time()
    hit = _REMOTE_ROOM_CACHE.get(mac)
    if hit and now - hit[0] < ttl:
        return hit[1]
    room = ""
    succeeded = False
    try:
        url = f"{get_registry_url(registry_url)}/api/v1/lookup?bssid={urllib.parse.quote(mac, safe='')}"
        res = (fetch_fn or _default_http_get)(url, 3.5)
        if isinstance(res, tuple):
            status, raw = res
            if int(status) == 200:
                data = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw))
                succeeded = True
            else:
                data = {}
        elif isinstance(res, dict):
            data = res
            succeeded = True
        else:
            data = {}
        matches = data.get("matches") or []
        if matches:
            room = str(matches[0].get("roomName") or "")
    except Exception:
        room = ""
        succeeded = False
    if succeeded:
        _REMOTE_ROOM_CACHE[mac] = (now, room)
    return room


def get_known_room_bssids(
    room_name: str,
    *,
    sync_enabled: bool = True,
    registry_url: Optional[str] = None,
    cache_path: Optional[Path] = None,
    platform: Optional[str] = None,
    fetch_fn: Optional[Callable[[str, float], Any]] = None,
    force_remote: bool = False,
) -> List[str]:
    """Return known normalized classroom AP BSSIDs from local cache (and VPS registry when enabled)."""
    norm_room = normalize_room_name(room_name)
    if not norm_room:
        return []

    local_cache = load_local_ap_cache(cache_path=cache_path, platform=platform)
    entries = list(local_cache.get(norm_room, []))

    if sync_enabled and (force_remote or not entries):
        remote_aps = fetch_room_aps(norm_room, registry_url=registry_url, fetch_fn=fetch_fn)
        if remote_aps:
            with _AP_CACHE_LOCK:
                fresh_cache = load_local_ap_cache(cache_path=cache_path, platform=platform)
                entries = list(fresh_cache.get(norm_room, []))
                cache_dirty = False
                existing_by_mac = {
                    normalize_bssid(e.get("bssid")): e
                    for e in entries
                    if normalize_bssid(e.get("bssid"))
                }
                for item in remote_aps:
                    mac = normalize_bssid(item.get("bssid"))
                    if not mac:
                        continue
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
                    fresh_cache[norm_room] = entries
                    try:
                        save_local_ap_cache(fresh_cache, cache_path=cache_path, platform=platform)
                    except Exception:
                        pass

    return _sort_room_ap_entries(entries)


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
    known_blocks: set[str] = set()
    other_room_exact: set[str] = set()
    local_cache = load_local_ap_cache(cache_path=cache_path, platform=platform)
    for r_key, r_items in local_cache.items():
        if r_key == norm_room:
            for item in r_items or []:
                mac = normalize_bssid(item.get("bssid"))
                if mac:
                    known.add(mac)
                    blk = bssid_physical_ap_base(mac)
                    if blk:
                        known_blocks.add(blk)
        else:
            for item in r_items or []:
                mac = normalize_bssid(item.get("bssid"))
                if mac:
                    other_room_exact.add(mac)

    cur_block = bssid_physical_ap_base(current_bssid)
    if current_bssid in known or (
        cur_block and cur_block in known_blocks and current_bssid not in other_room_exact
    ):
        return {
            "status": "matched",
            "bssid": current_bssid,
            "same_physical_ap": current_bssid not in known,
            "known_bssids": _sort_room_ap_entries(local_cache.get(norm_room, [])),
            "message": f"Classroom AP matched ({norm_room})",
        }

    if sync_enabled and norm_room:
        remote_aps = fetch_room_aps(norm_room, registry_url=registry_url, fetch_fn=fetch_fn)
        if remote_aps:
            with _AP_CACHE_LOCK:
                fresh_cache = load_local_ap_cache(cache_path=cache_path, platform=platform)
                cache_dirty = False
                entries = fresh_cache.setdefault(norm_room, [])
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
                    blk = bssid_physical_ap_base(mac)
                    if blk:
                        known_blocks.add(blk)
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
                        save_local_ap_cache(fresh_cache, cache_path=cache_path, platform=platform)
                    except Exception:
                        pass
                local_cache = fresh_cache

    known_sorted = _sort_room_ap_entries(local_cache.get(norm_room, []))
    if not known:
        label = norm_room or "this room"
        return {
            "status": "unknown",
            "bssid": current_bssid,
            "known_bssids": known_sorted,
            "message": f"No AP mapped for {label} yet",
        }

    if current_bssid in known or (
        cur_block and cur_block in known_blocks and current_bssid not in other_room_exact
    ):
        return {
            "status": "matched",
            "bssid": current_bssid,
            "same_physical_ap": current_bssid not in known,
            "known_bssids": known_sorted,
            "message": f"Classroom AP matched ({norm_room})",
        }

    return {
        "status": "different_ap",
        "bssid": current_bssid,
        "known_bssids": known_sorted,
        "message": "Different AP detected — refresh Wi-Fi once seated",
    }


def _get_iface_ip(
    *,
    platform: Optional[str] = None,
    run_fn: Callable[[List[str]], tuple[int, str, str]] = _default_run,
) -> str:
    plat = platform or sys.platform
    try:
        if plat == "darwin":
            global _MACOS_WIFI_DEV_CACHE
            if run_fn is _default_run and _MACOS_WIFI_DEV_CACHE:
                dev = _MACOS_WIFI_DEV_CACHE
            else:
                _, ports_out, _ = run_fn(["networksetup", "-listallhardwareports"])
                dev = parse_macos_wifi_device(ports_out)
                if run_fn is _default_run and dev:
                    _MACOS_WIFI_DEV_CACHE = dev
            rc, out, _ = run_fn(["ipconfig", "getifaddr", dev])
            if rc == 0:
                return str(out or "").strip()
    except Exception:
        pass
    return ""


def get_live_wifi_telemetry(
    target_room: str = "",
    *,
    sync_enabled: bool = True,
    wifi_info: Optional[Dict[str, Any]] = None,
    ip_addr: Optional[str] = None,
    registry_url: Optional[str] = None,
    cache_path: Optional[Path] = None,
    platform: Optional[str] = None,
    fetch_fn: Optional[Callable[[str, float], Any]] = None,
    run_fn: Callable[[List[str]], tuple[int, str, str]] = _default_run,
) -> Dict[str, Any]:
    """Build a compact live Wi-Fi & Room-AP visibility snapshot for the private AP HUD."""
    plat = platform or sys.platform
    info = dict(wifi_info) if wifi_info is not None else get_current_wifi_info(platform=plat, run_fn=run_fn)
    ip = str(ip_addr).strip() if ip_addr is not None else _get_iface_ip(platform=plat, run_fn=run_fn)
    ssid = str(info.get("ssid") or "").strip()
    bssid = normalize_bssid(info.get("bssid"))
    band = str(info.get("band") or "").strip()
    channel = info.get("channel")
    rssi_dbm = info.get("rssi_dbm")
    signal_pct = info.get("signal_pct")
    if signal_pct is None and rssi_dbm is not None:
        signal_pct = rssi_dbm_to_signal_pct(rssi_dbm)
    tx_mbps = info.get("tx_mbps")
    redacted = bool(info.get("redacted")) and not bool(bssid)

    campus_ssids = {"student", "student-5g", "student 5g"}
    on_campus = is_campus_ip(ip) or (ssid.lower() in campus_ssids)
    norm_room = normalize_room_name(target_room)

    ap_status = "off_campus" if not on_campus else ("redacted" if redacted else "unknown")
    if on_campus and norm_room:
        match = check_room_ap_match(
            norm_room,
            wifi_info=info,
            sync_enabled=sync_enabled,
            registry_url=registry_url,
            cache_path=cache_path,
            platform=plat,
            fetch_fn=fetch_fn,
            run_fn=run_fn,
        )
        ap_status = str(match.get("status") or ap_status)

    current_room = find_room_for_bssid(bssid, cache_path=cache_path, platform=plat, remote=sync_enabled, registry_url=registry_url, fetch_fn=fetch_fn) if (on_campus and bssid) else ""

    sig_part = ""
    if signal_pct is not None and rssi_dbm is not None:
        sig_part = f"{signal_pct}% ({int(rssi_dbm)} dBm)"
    elif signal_pct is not None:
        sig_part = f"{signal_pct}%"
    elif rssi_dbm is not None:
        sig_part = f"{int(rssi_dbm)} dBm"

    rf_parts: List[str] = []
    if sig_part:
        rf_parts.append(sig_part)
    if band and channel:
        rf_parts.append(f"{band} ch{channel}")
    elif band:
        rf_parts.append(band)
    elif channel:
        rf_parts.append(f"ch{channel}")
    if tx_mbps:
        rf_parts.append(f"{tx_mbps} Mbps")

    if not on_campus:
        kind = "danger"
        badge = "OFF CAMPUS"
    elif ap_status == "matched":
        kind = "safe"
        badge = f"SAFE · {norm_room}"
    elif ap_status == "different_ap":
        kind = "warn"
        badge = f"WRONG AP · {norm_room}" if norm_room else "WRONG AP"
    elif ap_status == "redacted":
        kind = "neutral"
        badge = f"CAMPUS · {norm_room}" if norm_room else "CAMPUS WI-FI"
    else:
        kind = "neutral"
        badge = f"UNMAPPED · {norm_room}" if norm_room else "CAMPUS WI-FI"

    headline = " · ".join([badge] + rf_parts)

    det_parts: List[str] = []
    if ssid:
        det_parts.append(ssid)
    if current_room:
        det_parts.append(f"You're in {current_room}")
    if bssid:
        det_parts.append(f"AP {bssid}")
    elif redacted and on_campus:
        det_parts.append("BSSID hidden by macOS")
    if ip:
        det_parts.append(f"IP {ip}")
    if not on_campus:
        det_parts.append("Connect to Student / Student-5G")
    elif ap_status == "different_ap":
        det_parts.append("Not classroom AP")
    elif ap_status == "unknown" and norm_room and bssid:
        det_parts.append("No AP mapped yet")

    detail = " · ".join(det_parts) or "Live Wi-Fi telemetry"

    return {
        "kind": kind,
        "ap_status": ap_status,
        "on_campus": on_campus,
        "target_room": norm_room,
        "current_room": current_room,
        "ssid": ssid,
        "bssid": bssid,
        "band": band,
        "channel": channel,
        "rssi_dbm": rssi_dbm,
        "signal_pct": signal_pct,
        "tx_mbps": tx_mbps,
        "ip": ip,
        "redacted": redacted,
        "headline": headline,
        "detail": detail,
    }


def default_install_state_path(platform: Optional[str] = None) -> Path:
    plat = platform or sys.platform
    if plat == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "XMUM-Attendance" / "install.json"
    return Path.home() / ".xmum-attendance-install.json"


def _load_install_state(state_path: Optional[Path] = None, *, platform: Optional[str] = None) -> Dict[str, Any]:
    target = state_path or default_install_state_path(platform=platform)
    with _INSTALL_STATE_LOCK:
        if target.is_file():
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
            except Exception:
                pass
    return {}


def _save_install_state(
    data: Dict[str, Any],
    state_path: Optional[Path] = None,
    *,
    platform: Optional[str] = None,
) -> Path:
    target = state_path or default_install_state_path(platform=platform)
    with _INSTALL_STATE_LOCK:
        return _atomic_write_json(target, data, platform=platform)


def get_or_create_install_id(
    state_path: Optional[Path] = None,
    *,
    platform: Optional[str] = None,
) -> str:
    """Return a persistent random anonymous UUID for this installation (never linked to Student ID)."""
    with _INSTALL_STATE_LOCK:
        state = _load_install_state(state_path=state_path, platform=platform)
        existing = str(state.get("installId") or "").strip().lower()
        if re.match(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", existing):
            return existing
        new_id = str(uuid.uuid4())
        state["installId"] = new_id
        try:
            _save_install_state(state, state_path=state_path, platform=platform)
        except Exception:
            pass
        return new_id


def _platform_label(platform: Optional[str] = None) -> str:
    plat = str(platform or sys.platform).lower()
    if plat == "darwin":
        return "macos"
    if plat == "win32":
        return "windows"
    if plat in ("ios", "android", "linux", "macos", "windows"):
        return plat
    return "linux"


def send_active_heartbeat(
    *,
    sync_enabled: bool = True,
    app_version: str = __version__,
    min_interval_sec: float = 86400.0,
    force: bool = False,
    registry_url: Optional[str] = None,
    state_path: Optional[Path] = None,
    platform: Optional[str] = None,
    post_fn: Optional[Callable[[str, Dict[str, Any], float], Any]] = None,
    now_fn: Callable[[], float] = time.time,
    timeout: float = 3.0,
) -> Dict[str, Any]:
    """Send an anonymous daily active-install heartbeat (UUID + platform + version only)."""
    if not sync_enabled:
        return {"sent": False, "reason": "disabled"}

    state = _load_install_state(state_path=state_path, platform=platform)
    install_id = get_or_create_install_id(state_path=state_path, platform=platform)
    state["installId"] = install_id

    now_ts = float(now_fn())
    last_ts = float(state.get("lastHeartbeatAt") or 0.0)
    last_ver = str(state.get("lastHeartbeatVersion") or "")
    if not force and last_ts > 0 and (now_ts - last_ts) < float(min_interval_sec) and last_ver == str(app_version):
        return {"sent": False, "reason": "throttled", "installId": install_id}

    payload = {
        "installId": install_id,
        "platform": _platform_label(platform),
        "appVersion": str(app_version or "").strip(),
    }
    base = get_registry_url(registry_url)
    poster = post_fn or _default_http_post
    try:
        res = poster(f"{base}/api/v1/heartbeat", payload, timeout)
        if isinstance(res, tuple):
            status, _ = res
            ok = int(status) == 200
            if ok:
                try:
                    with _INSTALL_STATE_LOCK:
                        fresh = _load_install_state(state_path=state_path, platform=platform)
                        fresh["installId"] = install_id
                        fresh["lastHeartbeatAt"] = now_ts
                        fresh["lastHeartbeatVersion"] = payload["appVersion"]
                        _save_install_state(fresh, state_path=state_path, platform=platform)
                except Exception:
                    pass
            return {"sent": ok, "installId": install_id, "platform": payload["platform"]}
    except Exception:
        pass
    return {"sent": False, "installId": install_id, "platform": payload["platform"]}

"""Cross-platform Campus Wi-Fi detection and auto-switching (Windows 10/11 & macOS)."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

DEFAULT_STUDENT_SSIDS = ["Student-5G", "student 5g", "Student", "student"]
CAMPUS_HOST = "acad.xmu.edu.my"


def is_campus_ip(ip: str) -> bool:
    return str(ip or "").strip().startswith("10.")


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


def ensure_campus_wifi(
    lookup_fn: Callable[[str], str] = _default_lookup,
    run_fn: Callable[[List[str]], tuple[int, str, str]] = _default_run,
    sleep_fn: Callable[[float], None] = time.sleep,
    platform: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    timeout_sec: Optional[float] = None,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Ensure Windows 10/11 or macOS is connected to XMUM Student Wi-Fi when in campus range.

    When ``force_refresh`` is True, forces a fresh Wi-Fi AP re-association even if
    already holding a 10.x.x.x IP so sticky corridor APs are dropped before check-in.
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
            target_ssid = select_student_ssid(parse_windows_profiles(prof_out), candidates)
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

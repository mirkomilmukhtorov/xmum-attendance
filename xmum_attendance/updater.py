"""Pure-stdlib GitHub Release update checker and self-updater for Desktop installs."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from . import __version__
from ._platform import app_data_path, atomic_write_json, clean_relaunch_env as _clean_relaunch_env
from .client import build_ssl_context

REPO_SLUG = "mirkomilmukhtorov/xmum-attendance"
RELEASES_API_URL = f"https://api.github.com/repos/{REPO_SLUG}/releases/latest"

_AUTO_UPDATE_FAIL_COOLDOWN_SEC = 6 * 3600
_AUTO_UPDATE_MAX_FAILS = 2

_ALLOWED_DOWNLOAD_HOSTS = {
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
}


class _AllowedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not is_allowed_download_url(resolved):
            raise ValueError(f"Blocked redirect to untrusted host: {resolved}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def parse_version(tag: str) -> Tuple[int, ...]:
    """Parse tag like 'v1.1.0' or '1.2.3-beta' into a numeric comparison tuple."""
    clean = str(tag or "").strip().lstrip("vV")
    if not clean:
        return (0,)
    parts = []
    for seg in clean.split("."):
        digits = ""
        for ch in seg:
            if ch.isdigit():
                digits += ch
            else:
                break
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts) if parts else (0,)


def is_newer_version(latest: str, current: str) -> bool:
    """Return True if latest semantic version is strictly greater than current."""
    a = parse_version(latest)
    b = parse_version(current)
    max_len = max(len(a), len(b))
    a_pad = a + (0,) * (max_len - len(a))
    b_pad = b + (0,) * (max_len - len(b))
    return a_pad > b_pad


def is_allowed_download_url(url: str) -> bool:
    """Verify release download URL uses HTTPS on GitHub hosts only."""
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
    except Exception:
        return False
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    return host in _ALLOWED_DOWNLOAD_HOSTS or host.endswith(".githubusercontent.com")


def detect_install_mode(
    executable: Optional[str] = None,
    platform: Optional[str] = None,
    frozen: Optional[bool] = None,
    pkg_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Identify how the app is currently installed so updates apply cleanly."""
    plat = platform or sys.platform
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    exe = executable or sys.executable

    if is_frozen and plat == "darwin":
        exe_path = Path(exe).resolve()
        for parent in [exe_path] + list(exe_path.parents):
            if parent.name.endswith(".app"):
                return {"mode": "macos_app", "app_path": parent}

    if is_frozen and plat == "win32":
        exe_path = Path(exe).resolve()
        if (exe_path.parent / "_internal").is_dir():
            return {"mode": "windows_onedir", "exe_path": exe_path, "app_dir": exe_path.parent}
        return {"mode": "windows_exe", "exe_path": exe_path}

    repo_root = pkg_dir or Path(__file__).resolve().parent.parent
    if (repo_root / ".git").exists():
        return {"mode": "git_checkout", "repo_dir": repo_root}

    return {"mode": "manual"}


def _is_readonly_macos_mount(app_path: Path) -> bool:
    posix = app_path.as_posix()
    return posix.startswith("/Volumes/") or "apptranslocation" in posix.lower()


def _is_dir_writable(path: Path) -> bool:
    if not path.is_dir():
        return False
    if sys.platform == "win32":
        if not os.access(path, os.W_OK):
            return False
        fd = None
        probe_path = ""
        try:
            fd, probe_path = tempfile.mkstemp(prefix=".xmum-write-test-", dir=str(path))
            return True
        except OSError:
            return False
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if probe_path:
                try:
                    os.unlink(probe_path)
                except OSError:
                    pass
    return os.access(path, os.W_OK)


def can_auto_update(install_info: Optional[Dict[str, Any]] = None) -> bool:
    """Return True only when the active installation is a writable packaged desktop app."""
    info = install_info or detect_install_mode()
    mode = info.get("mode", "manual")
    if mode == "macos_app":
        app_path = Path(info["app_path"])
        if _is_readonly_macos_mount(app_path):
            return False
        return _is_dir_writable(app_path.parent)
    if mode == "windows_exe":
        exe_path = Path(info["exe_path"])
        return _is_dir_writable(exe_path.parent)
    if mode == "windows_onedir":
        app_dir = Path(info.get("app_dir") or Path(info["exe_path"]).parent)
        return _is_dir_writable(app_dir) and _is_dir_writable(app_dir.parent)
    return False


def default_updater_state_path(platform: Optional[str] = None) -> Path:
    return app_data_path("updater-state.json", ".xmum-attendance-updater.json", platform=platform)


def load_auto_update_state(
    state_path: Optional[Path] = None,
    platform: Optional[str] = None,
) -> Dict[str, Any]:
    target = state_path or default_updater_state_path(platform=platform)
    if not target.is_file():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def save_auto_update_state(
    state: Dict[str, Any],
    state_path: Optional[Path] = None,
    platform: Optional[str] = None,
) -> None:
    target = state_path or default_updater_state_path(platform=platform)
    try:
        atomic_write_json(target, state or {}, platform=platform)
    except Exception:
        pass


def should_attempt_auto_update(
    version: str,
    *,
    state_path: Optional[Path] = None,
    platform: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> bool:
    """Guard against endless background retry loops on broken assets or offline networks."""
    clean_ver = str(version or "").strip().lstrip("vV")
    if not clean_ver:
        return False
    st = load_auto_update_state(state_path=state_path, platform=platform)
    failed_ver = str(st.get("last_failed_version") or "").strip().lstrip("vV")
    if failed_ver != clean_ver:
        return True
    fail_count = int(st.get("fail_count") or 0)
    if fail_count >= _AUTO_UPDATE_MAX_FAILS:
        return False
    failed_at = float(st.get("failed_at") or 0.0)
    ref_now = float(now_ts) if now_ts is not None else time.time()
    if failed_at > 0 and (ref_now - failed_at) < _AUTO_UPDATE_FAIL_COOLDOWN_SEC:
        return False
    return True


def record_auto_update_failure(
    version: str,
    error: str = "",
    *,
    state_path: Optional[Path] = None,
    platform: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> None:
    clean_ver = str(version or "").strip().lstrip("vV")
    if not clean_ver:
        return
    st = load_auto_update_state(state_path=state_path, platform=platform)
    prev_ver = str(st.get("last_failed_version") or "").strip().lstrip("vV")
    count = int(st.get("fail_count") or 0) + 1 if prev_ver == clean_ver else 1
    ref_now = float(now_ts) if now_ts is not None else time.time()
    save_auto_update_state(
        {
            "last_failed_version": clean_ver,
            "failed_at": int(ref_now),
            "fail_count": count,
            "last_error": str(error or "")[:240],
        },
        state_path=state_path,
        platform=platform,
    )


def clear_auto_update_failure(
    *,
    state_path: Optional[Path] = None,
    platform: Optional[str] = None,
) -> None:
    target = state_path or default_updater_state_path(platform=platform)
    try:
        if target.exists():
            target.unlink()
    except Exception:
        pass


def _default_fetch_json(url: str, headers: Dict[str, str], timeout: float) -> Tuple[int, bytes]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=build_ssl_context()))
    with opener.open(req, timeout=timeout) as resp:
        return resp.status, resp.read()


def check_for_update(
    current_version: str = __version__,
    platform: Optional[str] = None,
    fetch_fn: Optional[Callable[[str, Dict[str, str], float], Any]] = None,
    timeout: float = 4.0,
    raise_on_error: bool = False,
    attempts: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Query GitHub latest release and return update metadata if newer version exists."""
    plat = platform or sys.platform
    headers = {
        "User-Agent": f"xmum-attendance/{current_version}",
        "Accept": "application/vnd.github+json",
    }
    fetcher = fetch_fn or _default_fetch_json
    max_attempts = max(1, int(attempts)) if attempts is not None else (2 if fetch_fn is None else 1)
    data = None
    for attempt in range(1, max_attempts + 1):
        try:
            raw = fetcher(RELEASES_API_URL, headers, timeout)
            if isinstance(raw, tuple):
                status, payload = raw
                if int(status) != 200:
                    if raise_on_error:
                        raise RuntimeError(f"GitHub releases returned HTTP {status}")
                    return None
                data = json.loads(payload.decode("utf-8") if isinstance(payload, (bytes, bytearray)) else str(payload))
            elif isinstance(raw, (bytes, bytearray, str)):
                data = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
            elif isinstance(raw, dict):
                data = raw
            else:
                if raise_on_error:
                    raise RuntimeError("Invalid GitHub releases payload")
                return None
            break
        except Exception as exc:
            if attempt < max_attempts and is_transient_network_error(exc):
                time.sleep(1.5)
                continue
            if raise_on_error:
                raise
            return None
    if not isinstance(data, dict):
        return None

    tag = str(data.get("tag_name") or "").strip()
    if not tag or not is_newer_version(tag, current_version):
        return None

    target_asset = ""
    if plat == "darwin":
        target_asset = "XMUM-Attendance-macOS.dmg"
    elif plat == "win32":
        target_asset = "XMUM-Attendance-Windows.exe"

    def _find_asset(name: str) -> Tuple[str, str, str, int]:
        if not name:
            return "", "", "", 0
        for asset in data.get("assets") or []:
            if asset.get("name") == name:
                candidate = str(asset.get("browser_download_url") or "")
                if is_allowed_download_url(candidate):
                    sha = ""
                    raw_digest = str(asset.get("digest") or "").strip()
                    if raw_digest.lower().startswith("sha256:"):
                        cand_hex = raw_digest.split(":", 1)[1].strip().lower()
                        if len(cand_hex) == 64 and all(ch in "0123456789abcdef" for ch in cand_hex):
                            sha = cand_hex
                    try:
                        size = int(asset.get("size") or 0)
                    except (TypeError, ValueError):
                        size = 0
                    return candidate, name, sha, size
                break
        return "", "", "", 0

    asset_url, asset_name, asset_sha256, asset_size = _find_asset(target_asset)
    onedir_url, onedir_name, onedir_sha256, onedir_size = (
        _find_asset("XMUM-Attendance-Windows.zip") if plat == "win32" else ("", "", "", 0)
    )

    html_url = str(data.get("html_url") or f"https://github.com/{REPO_SLUG}/releases/latest")
    result = {
        "version": tag.lstrip("vV"),
        "tag": tag,
        "release_url": html_url,
        "asset_url": asset_url,
        "asset_name": asset_name,
        "asset_sha256": asset_sha256,
        "asset_size": asset_size,
        "notes": str(data.get("body") or ""),
        "preserves_login_note": "Saved login & settings stay preserved.",
    }
    if onedir_url:
        result["onedir_asset_url"] = onedir_url
        result["onedir_asset_name"] = onedir_name
        result["onedir_asset_sha256"] = onedir_sha256
        result["onedir_asset_size"] = onedir_size
    return result


def is_transient_network_error(exc: BaseException) -> bool:
    """Return True if an update error looks like a transient DNS/Wi-Fi/network hiccup."""
    if isinstance(exc, urllib.error.HTTPError):
        return int(getattr(exc, "code", 0) or 0) in (408, 429, 500, 502, 503, 504)
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, ssl.SSLError):
            return False
        return True
    if isinstance(exc, (socket.gaierror, socket.timeout, TimeoutError, ConnectionError, http.client.IncompleteRead)):
        return True
    low = str(exc or "").lower()
    return any(
        tok in low
        for tok in (
            "nodename nor servname",
            "temporary failure in name resolution",
            "getaddrinfo failed",
            "network is unreachable",
            "name or service not known",
            "timed out",
            "connection reset",
            "broken pipe",
            "remote end closed",
        )
    )


def format_update_error(exc: BaseException) -> str:
    """Convert raw urllib/socket errors into concise, user-friendly status copy."""
    if isinstance(exc, urllib.error.HTTPError):
        code = int(getattr(exc, "code", 0) or 0)
        if code == 404:
            return "Update file is still uploading on GitHub — retry in a minute."
        if code >= 500 or code in (408, 429):
            return f"GitHub is temporarily busy (HTTP {code}) — please retry."
        return f"Download failed (HTTP {code})."
    raw = str(exc or "").strip()
    low = raw.lower()
    if any(
        tok in low
        for tok in (
            "nodename nor servname",
            "temporary failure in name resolution",
            "getaddrinfo failed",
            "name or service not known",
            "network is unreachable",
            "no route to host",
        )
    ):
        return "Couldn't reach GitHub — wait for Wi-Fi to reconnect, then retry."
    if "timed out" in low or isinstance(exc, (socket.timeout, TimeoutError)):
        return "GitHub took too long to respond — please retry."
    if "ssl" in low or "certificate" in low or isinstance(exc, ssl.SSLError):
        return "Secure connection interrupted — sign in to campus Wi-Fi and retry."
    if (
        isinstance(exc, http.client.IncompleteRead)
        or "connection reset" in low
        or "remote end closed" in low
        or "broken pipe" in low
        or "incompleteread" in low
    ):
        return "Download interrupted while switching Wi-Fi — please retry."
    return raw or "Could not download update."


def _download_file(
    url: str,
    dest: Path,
    on_progress: Optional[Callable[[str], None]] = None,
    on_detail: Optional[Callable[[Dict[str, Any]], None]] = None,
    expected_sha256: str = "",
    max_attempts: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    if not is_allowed_download_url(url):
        raise ValueError(f"Refusing untrusted update URL: {url}")

    req = urllib.request.Request(url, headers={"User-Agent": f"xmum-attendance/{__version__}"}, method="GET")
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=build_ssl_context()),
        _AllowedRedirectHandler(),
    )
    attempts = max(1, int(max_attempts))
    for attempt in range(1, attempts + 1):
        hasher = hashlib.sha256()
        try:
            with opener.open(req, timeout=60.0) as resp:
                total = int(resp.headers.get("Content-Length") or 0)
                downloaded = 0
                start_t = time.monotonic()
                last_emit_t = 0.0
                last_speed_t = start_t
                last_speed_bytes = 0
                ewma_bps = 0.0
                last_pct = -1

                if on_detail:
                    on_detail(
                        {
                            "phase": "downloading",
                            "progress": 0.0 if total > 0 else None,
                            "downloadedBytes": 0,
                            "totalBytes": total,
                            "speedBps": 0,
                            "indeterminate": total <= 0,
                        }
                    )

                with open(dest, "wb") as fh:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        fh.write(chunk)
                        hasher.update(chunk)
                        downloaded += len(chunk)
                        now = time.monotonic()

                        dt_speed = now - last_speed_t
                        if dt_speed >= 0.12:
                            inst_bps = (downloaded - last_speed_bytes) / dt_speed
                            ewma_bps = inst_bps if ewma_bps <= 0.0 else (0.35 * inst_bps + 0.65 * ewma_bps)
                            last_speed_t = now
                            last_speed_bytes = downloaded
                        elif ewma_bps <= 0.0 and (now - start_t) > 0.02:
                            ewma_bps = downloaded / (now - start_t)

                        pct = min(100, int((downloaded * 100) / total)) if total > 0 else -1
                        finished = total > 0 and downloaded >= total

                        if on_detail and (finished or last_emit_t == 0.0 or (now - last_emit_t) >= 0.08):
                            last_emit_t = now
                            on_detail(
                                {
                                    "phase": "downloading",
                                    "progress": min(1.0, downloaded / total) if total > 0 else None,
                                    "downloadedBytes": downloaded,
                                    "totalBytes": total,
                                    "speedBps": int(max(0.0, ewma_bps)),
                                    "indeterminate": total <= 0,
                                }
                            )

                        if on_progress and total > 0 and pct != last_pct:
                            last_pct = pct
                            on_progress(f"Downloading update… {pct}%")

                if total > 0 and downloaded < total:
                    raise ConnectionError(f"Incomplete download ({downloaded}/{total} bytes)")

                if expected_sha256:
                    actual_sha = hasher.hexdigest().lower()
                    if actual_sha != expected_sha256.strip().lower():
                        try:
                            dest.unlink(missing_ok=True)
                        except Exception:
                            pass
                        raise RuntimeError("Downloaded update failed checksum verification.")

                if downloaded > 0:
                    if on_progress and total > 0 and last_pct < 100:
                        on_progress("Downloading update… 100%")
                    if on_detail:
                        on_detail(
                            {
                                "phase": "downloading",
                                "progress": 1.0,
                                "downloadedBytes": downloaded,
                                "totalBytes": total if total > 0 else downloaded,
                                "speedBps": int(max(0.0, ewma_bps)),
                                "indeterminate": False,
                            }
                        )
                return
        except Exception as exc:
            try:
                dest.unlink(missing_ok=True)
            except Exception:
                pass
            if attempt < attempts and is_transient_network_error(exc):
                if on_detail:
                    on_detail(
                        {
                            "phase": "connecting",
                            "progress": 0.0,
                            "indeterminate": True,
                            "message": f"Waiting for Wi-Fi… (retry {attempt + 1}/{attempts})",
                        }
                    )
                if on_progress:
                    on_progress(f"Waiting for Wi-Fi… (retry {attempt + 1}/{attempts})")
                sleep_fn(2.0 * attempt)
                continue
            raise


def _verify_macos_app_bundle(app_dir: Path) -> None:
    plist = app_dir / "Contents" / "Info.plist"
    macos_dir = app_dir / "Contents" / "MacOS"
    if not plist.is_file() or not macos_dir.is_dir():
        raise RuntimeError("Staged Attendance.app bundle is incomplete.")
    binaries = [p for p in macos_dir.iterdir() if p.is_file() and p.stat().st_size > 0]
    if not binaries:
        raise RuntimeError("Staged Attendance.app is missing its executable.")


def _verify_windows_exe(exe_file: Path, *, min_size: int = 500_000) -> None:
    if not exe_file.is_file() or exe_file.stat().st_size < min_size:
        exe_file.unlink(missing_ok=True)
        raise RuntimeError("Downloaded executable appears incomplete.")
    with open(exe_file, "rb") as fh:
        magic = fh.read(2)
    if magic != b"MZ":
        exe_file.unlink(missing_ok=True)
        raise RuntimeError("Downloaded file is not a valid Windows executable.")


def _safe_extract_windows_onedir_zip(zip_path: Path, dest_dir: Path, exe_name: str = "XMUM-Attendance-Windows.exe") -> Path:
    """Safely extract a PyInstaller --onedir ZIP (blocking ZipSlip & symlinks) and return its bundle root."""
    dest_root = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            raw_name = member.filename
            if not raw_name:
                continue
            norm = raw_name.replace("\\", "/")
            if norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":"):
                raise RuntimeError(f"Unsafe absolute path in update archive: {raw_name}")
            parts = [p for p in norm.split("/") if p and p != "."]
            if any(p == ".." for p in parts):
                raise RuntimeError(f"Unsafe path traversal in update archive: {raw_name}")
            unix_mode = (member.external_attr >> 16) & 0o170000
            if unix_mode == 0o120000:
                raise RuntimeError(f"Unsafe symlink entry in update archive: {raw_name}")
            target = (dest_root / Path(*parts)).resolve() if parts else dest_root
            if target != dest_root and dest_root not in target.parents:
                raise RuntimeError(f"Archive entry escapes extraction root: {raw_name}")
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r") as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)

    candidates = [dest_root / "XMUM-Attendance-Windows", dest_root]
    for cand in candidates:
        exe_file = cand / exe_name
        if not exe_file.is_file():
            exe_file = cand / "XMUM-Attendance-Windows.exe"
        if exe_file.is_file() and (cand / "_internal").is_dir():
            _verify_windows_exe(exe_file, min_size=50_000)
            return cand
    raise RuntimeError("Staged Windows bundle is missing XMUM-Attendance-Windows.exe or _internal.")


def _resolve_stage_asset(mode: str, update_info: Dict[str, Any]) -> Tuple[str, str]:
    if mode == "windows_onedir":
        zurl = str(update_info.get("onedir_asset_url") or "")
        zsha = str(update_info.get("onedir_asset_sha256") or "").strip().lower()
        if zurl and is_allowed_download_url(zurl):
            return zurl, zsha
        fallback_url = str(update_info.get("asset_url") or "")
        if fallback_url.lower().endswith(".zip") and is_allowed_download_url(fallback_url):
            return fallback_url, str(update_info.get("asset_sha256") or "").strip().lower()
        return "", ""
    return (
        str(update_info.get("asset_url") or ""),
        str(update_info.get("asset_sha256") or "").strip().lower(),
    )


def stage_update(
    update_info: Dict[str, Any],
    on_progress: Optional[Callable[[str], None]] = None,
    install_info: Optional[Dict[str, Any]] = None,
    on_detail: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Download, verify, and unpack a desktop release without interrupting the running app."""
    info = install_info or detect_install_mode()
    mode = info.get("mode", "manual")
    asset_url, expected_sha256 = _resolve_stage_asset(mode, update_info)
    ver = str(update_info.get("version") or update_info.get("tag") or "").strip().lstrip("vV")

    def emit_phase(
        phase: str,
        message: str,
        *,
        progress: Optional[float] = None,
        indeterminate: bool = True,
    ) -> None:
        if on_detail:
            on_detail(
                {
                    "phase": phase,
                    "message": message,
                    "progress": progress,
                    "indeterminate": indeterminate,
                }
            )
        if on_progress:
            on_progress(message)

    if not asset_url or not is_allowed_download_url(asset_url):
        return {"status": "unsupported", "mode": mode, "reason": "no_asset_url"}

    if mode == "macos_app":
        app_path = Path(info["app_path"])
        if _is_readonly_macos_mount(app_path) or not _is_dir_writable(app_path.parent):
            return {"status": "unsupported", "mode": mode, "reason": "not_writable"}

        tmp_dir = Path(tempfile.mkdtemp(prefix="xmum-update-"))
        dmg_path = tmp_dir / "XMUM-Attendance-macOS.dmg"
        mnt_dir = tmp_dir / "mnt"
        staged_app = tmp_dir / "Attendance.app"
        mnt_dir.mkdir(parents=True, exist_ok=True)
        try:
            emit_phase("connecting", "Connecting to GitHub…", progress=0.0, indeterminate=True)
            _download_file(
                asset_url,
                dmg_path,
                on_progress=on_progress,
                on_detail=on_detail,
                expected_sha256=expected_sha256,
            )

            emit_phase("installing", "Mounting installer…", progress=1.0, indeterminate=True)
            subprocess.run(
                ["hdiutil", "attach", "-nobrowse", "-quiet", "-mountpoint", str(mnt_dir), str(dmg_path)],
                check=True,
            )
            try:
                src_app = mnt_dir / "Attendance.app"
                if not src_app.exists():
                    raise RuntimeError("Attendance.app not found inside DMG")
                emit_phase("installing", "Preparing Attendance.app…", progress=1.0, indeterminate=True)
                subprocess.run(["ditto", str(src_app), str(staged_app)], check=True)
            finally:
                det = subprocess.run(["hdiutil", "detach", "-quiet", str(mnt_dir)], check=False)
                if det.returncode != 0:
                    subprocess.run(["hdiutil", "detach", "-force", "-quiet", str(mnt_dir)], check=False)

            dmg_path.unlink(missing_ok=True)
            emit_phase("installing", "Verifying update…", progress=1.0, indeterminate=True)
            subprocess.run(["xattr", "-cr", str(staged_app)], check=False)
            _verify_macos_app_bundle(staged_app)
            return {
                "status": "staged",
                "mode": "macos_app",
                "version": ver,
                "app_path": str(app_path),
                "staged_app": str(staged_app),
                "tmp_dir": str(tmp_dir),
            }
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    if mode == "windows_exe":
        exe_path = Path(info["exe_path"])
        if not _is_dir_writable(exe_path.parent):
            return {"status": "unsupported", "mode": mode, "reason": "not_writable"}
        tmp_exe = exe_path.with_suffix(".exe.new")
        try:
            emit_phase("connecting", "Connecting to GitHub…", progress=0.0, indeterminate=True)
            _download_file(
                asset_url,
                tmp_exe,
                on_progress=on_progress,
                on_detail=on_detail,
                expected_sha256=expected_sha256,
            )
            emit_phase("installing", "Verifying update…", progress=1.0, indeterminate=True)
            _verify_windows_exe(tmp_exe)
            return {
                "status": "staged",
                "mode": "windows_exe",
                "version": ver,
                "exe_path": str(exe_path),
                "staged_exe": str(tmp_exe),
            }
        except Exception:
            tmp_exe.unlink(missing_ok=True)
            raise

    if mode == "windows_onedir":
        exe_path = Path(info["exe_path"])
        app_dir = Path(info.get("app_dir") or exe_path.parent)
        if not _is_dir_writable(app_dir) or not _is_dir_writable(app_dir.parent):
            return {"status": "unsupported", "mode": mode, "reason": "not_writable"}
        tmp_dir = Path(tempfile.mkdtemp(prefix=".xmum-onedir-stage-", dir=str(app_dir.parent)))
        zip_path = tmp_dir / "XMUM-Attendance-Windows.zip"
        extract_dir = tmp_dir / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)
        try:
            emit_phase("connecting", "Connecting to GitHub…", progress=0.0, indeterminate=True)
            _download_file(
                asset_url,
                zip_path,
                on_progress=on_progress,
                on_detail=on_detail,
                expected_sha256=expected_sha256,
            )
            emit_phase("installing", "Extracting fast-launch update…", progress=1.0, indeterminate=True)
            bundle_root = _safe_extract_windows_onedir_zip(zip_path, extract_dir, exe_name=exe_path.name)
            zip_path.unlink(missing_ok=True)
            return {
                "status": "staged",
                "mode": "windows_onedir",
                "version": ver,
                "app_dir": str(app_dir),
                "exe_name": exe_path.name,
                "staged_dir": str(bundle_root),
                "tmp_dir": str(tmp_dir),
            }
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    return {"status": "unsupported", "mode": mode, "reason": "unsupported_mode"}


def commit_staged_update(
    staged_info: Dict[str, Any],
    *,
    relaunch: bool = True,
    pid: Optional[int] = None,
) -> Dict[str, Any]:
    """Spawn a detached swap helper to apply a previously staged update after this process exits."""
    if not isinstance(staged_info, dict) or staged_info.get("status") != "staged":
        raise ValueError("No staged update ready to commit")

    mode = str(staged_info.get("mode") or "")
    target_pid = int(pid if pid is not None else os.getpid())

    if mode == "macos_app":
        app_path = Path(str(staged_info["app_path"]))
        staged_app = Path(str(staged_info["staged_app"]))
        tmp_dir = Path(str(staged_info["tmp_dir"]))
        if not staged_app.exists():
            raise RuntimeError("Staged macOS app bundle is no longer available.")
        backup_path = app_path.parent / f".{app_path.name}.prev"
        swap_script = tmp_dir / "swap.sh"
        relaunch_line = f"  open -a {shlex.quote(str(app_path))}\n" if relaunch else ""
        swap_script.write_text(
            "#!/bin/sh\n"
            f"PID={target_pid}\n"
            "while kill -0 \"$PID\" 2>/dev/null; do sleep 0.2; done\n"
            f"APP={shlex.quote(str(app_path))}\n"
            f"STAGED={shlex.quote(str(staged_app))}\n"
            f"BACKUP={shlex.quote(str(backup_path))}\n"
            f"STAGE_DIR={shlex.quote(str(tmp_dir))}\n"
            "rm -rf \"$BACKUP\"\n"
            "if [ -e \"$APP\" ]; then mv \"$APP\" \"$BACKUP\" || { rm -rf \"$STAGE_DIR\"; exit 1; }; fi\n"
            "if mv \"$STAGED\" \"$APP\"; then\n"
            "  rm -rf \"$BACKUP\"\n"
            "  rm -rf \"$STAGE_DIR\"\n"
            f"{relaunch_line}"
            "else\n"
            "  if [ -e \"$BACKUP\" ]; then rm -rf \"$APP\" && mv \"$BACKUP\" \"$APP\"; fi\n"
            "  rm -rf \"$STAGE_DIR\"\n"
            "  exit 1\n"
            "fi\n",
            encoding="utf-8",
        )
        os.chmod(swap_script, 0o700)
        subprocess.Popen(["/bin/sh", str(swap_script)], start_new_session=True)
        return {
            "status": "restarting" if relaunch else "scheduled_on_quit",
            "message": "Update ready — restarting Attendance…" if relaunch else "Update will install on exit.",
        }

    if mode == "windows_exe":
        exe_path = Path(str(staged_info["exe_path"]))
        tmp_exe = Path(str(staged_info["staged_exe"]))
        if not tmp_exe.is_file():
            raise RuntimeError("Staged Windows executable is no longer available.")
        bat_path = exe_path.parent / "_xmum_update.bat"
        src_esc = str(tmp_exe).replace("%", "%%")
        dst_esc = str(exe_path).replace("%", "%%")
        relaunch_line = 'set "PYINSTALLER_RESET_ENVIRONMENT=1"\r\nstart "" "!DST!"\r\n' if relaunch else ""
        bat_path.write_text(
            "@echo off\r\n"
            "chcp 65001 >NUL\r\n"
            "setlocal disabledelayedexpansion\r\n"
            f'set "SRC={src_esc}"\r\n'
            f'set "DST={dst_esc}"\r\n'
            'set "OLD=%DST%.old"\r\n'
            "setlocal enabledelayedexpansion\r\n"
            f':wait\r\ntasklist /FI "PID eq {target_pid}" 2>NUL | find "{target_pid}" >NUL\r\n'
            "if not errorlevel 1 (\r\n  ping -n 2 127.0.0.1 >NUL\r\n  goto wait\r\n)\r\n"
            "set RETRIES=0\r\n"
            ":swap\r\n"
            'if exist "!DST!" if exist "!OLD!" del /F /Q "!OLD!" >NUL 2>&1\r\n'
            'set "SWAP_OK=0"\r\n'
            'if exist "!SRC!" (\r\n'
            '  move /Y "!SRC!" "!DST!" >NUL 2>&1\r\n'
            '  if not errorlevel 1 if exist "!DST!" set "SWAP_OK=1"\r\n'
            '  if "!SWAP_OK!"=="0" (\r\n'
            '    if exist "!SRC!" if exist "!DST!" move /Y "!DST!" "!OLD!" >NUL 2>&1\r\n'
            '    if exist "!SRC!" move /Y "!SRC!" "!DST!" >NUL 2>&1\r\n'
            '    if not errorlevel 1 if exist "!DST!" set "SWAP_OK=1"\r\n'
            "  )\r\n"
            ")\r\n"
            'if "!SWAP_OK!"=="0" (\r\n'
            "  set /a RETRIES+=1\r\n"
            "  if !RETRIES! LSS 15 (\r\n"
            "    ping -n 2 127.0.0.1 >NUL\r\n"
            "    goto swap\r\n"
            "  )\r\n"
            '  if not exist "!DST!" if exist "!OLD!" move /Y "!OLD!" "!DST!" >NUL 2>&1\r\n'
            '  if exist "!SRC!" del /F /Q "!SRC!" >NUL 2>&1\r\n'
            "  goto done\r\n"
            ")\r\n"
            'if exist "!DST!" if exist "!OLD!" del /F /Q "!OLD!" >NUL 2>&1\r\n'
            f"{relaunch_line}"
            ":done\r\n"
            "endlocal\r\n"
            'del "%~f0"\r\n',
            encoding="utf-8",
            newline="",
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        bat_env = _clean_relaunch_env()
        bat_env["XMUM_UPD_BAT"] = str(bat_path)
        subprocess.Popen(
            ["cmd", "/d", "/c", "call", "%XMUM_UPD_BAT%"],
            creationflags=creationflags,
            env=bat_env,
        )
        return {
            "status": "restarting" if relaunch else "scheduled_on_quit",
            "message": "Update ready — restarting Attendance…" if relaunch else "Update will install on exit.",
        }

    if mode == "windows_onedir":
        app_dir = Path(str(staged_info["app_dir"]))
        staged_dir = Path(str(staged_info["staged_dir"]))
        tmp_dir = Path(str(staged_info["tmp_dir"]))
        exe_name = str(staged_info.get("exe_name") or "XMUM-Attendance-Windows.exe")
        if not staged_dir.is_dir() or not (staged_dir / exe_name).is_file():
            raise RuntimeError("Staged Windows app folder is no longer available.")
        old_dir = app_dir.parent / f"{app_dir.name}.old"
        bat_path = app_dir.parent / "_xmum_update.bat"
        src_esc = str(staged_dir).replace("%", "%%")
        dst_esc = str(app_dir).replace("%", "%%")
        old_esc = str(old_dir).replace("%", "%%")
        tmp_esc = str(tmp_dir).replace("%", "%%")
        exe_esc = str(app_dir / exe_name).replace("%", "%%")
        relaunch_line = 'set "PYINSTALLER_RESET_ENVIRONMENT=1"\r\nstart "" "!EXE!"\r\n' if relaunch else ""
        bat_path.write_text(
            "@echo off\r\n"
            "chcp 65001 >NUL\r\n"
            "setlocal disabledelayedexpansion\r\n"
            f'set "SRC={src_esc}"\r\n'
            f'set "DST={dst_esc}"\r\n'
            f'set "OLD={old_esc}"\r\n'
            f'set "STAGE_TMP={tmp_esc}"\r\n'
            f'set "EXE={exe_esc}"\r\n'
            "setlocal enabledelayedexpansion\r\n"
            f':wait\r\ntasklist /FI "PID eq {target_pid}" 2>NUL | find "{target_pid}" >NUL\r\n'
            "if not errorlevel 1 (\r\n  ping -n 2 127.0.0.1 >NUL\r\n  goto wait\r\n)\r\n"
            "set RETRIES=0\r\n"
            ":swap\r\n"
            'if exist "!OLD!" rmdir /S /Q "!OLD!" >NUL 2>&1\r\n'
            'set "SWAP_OK=0"\r\n'
            'if exist "!SRC!" (\r\n'
            '  if exist "!DST!" move /Y "!DST!" "!OLD!" >NUL 2>&1\r\n'
            '  if not exist "!DST!" (\r\n'
            '    move /Y "!SRC!" "!DST!" >NUL 2>&1\r\n'
            '    if not errorlevel 1 if exist "!DST!" set "SWAP_OK=1"\r\n'
            "  )\r\n"
            ")\r\n"
            'if "!SWAP_OK!"=="0" (\r\n'
            "  set /a RETRIES+=1\r\n"
            "  if !RETRIES! LSS 15 (\r\n"
            "    ping -n 2 127.0.0.1 >NUL\r\n"
            "    goto swap\r\n"
            "  )\r\n"
            '  if not exist "!DST!" if exist "!OLD!" move /Y "!OLD!" "!DST!" >NUL 2>&1\r\n'
            '  if exist "!STAGE_TMP!" rmdir /S /Q "!STAGE_TMP!" >NUL 2>&1\r\n'
            "  goto done\r\n"
            ")\r\n"
            'if exist "!OLD!" rmdir /S /Q "!OLD!" >NUL 2>&1\r\n'
            'if exist "!STAGE_TMP!" rmdir /S /Q "!STAGE_TMP!" >NUL 2>&1\r\n'
            f"{relaunch_line}"
            ":done\r\n"
            "endlocal\r\n"
            'del "%~f0"\r\n',
            encoding="utf-8",
            newline="",
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        bat_env = _clean_relaunch_env()
        bat_env["XMUM_UPD_BAT"] = str(bat_path)
        subprocess.Popen(
            ["cmd", "/d", "/c", "call", "%XMUM_UPD_BAT%"],
            creationflags=creationflags,
            env=bat_env,
        )
        return {
            "status": "restarting" if relaunch else "scheduled_on_quit",
            "message": "Update ready — restarting Attendance…" if relaunch else "Update will install on exit.",
        }

    raise ValueError(f"Unsupported staged update mode: {mode}")


def cleanup_staged_update(staged_info: Optional[Dict[str, Any]]) -> None:
    """Best-effort cleanup of an uncommitted staged update directory/file."""
    if not isinstance(staged_info, dict):
        return
    mode = str(staged_info.get("mode") or "")
    try:
        if mode in ("macos_app", "windows_onedir") and staged_info.get("tmp_dir"):
            shutil.rmtree(str(staged_info["tmp_dir"]), ignore_errors=True)
        elif mode == "windows_exe" and staged_info.get("staged_exe"):
            Path(str(staged_info["staged_exe"])).unlink(missing_ok=True)
    except Exception:
        pass


def apply_update(
    update_info: Dict[str, Any],
    on_progress: Optional[Callable[[str], None]] = None,
    install_info: Optional[Dict[str, Any]] = None,
    on_detail: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Download and install the new release matching the active installation type."""
    info = install_info or detect_install_mode()
    mode = info.get("mode", "manual")
    asset_url, _ = _resolve_stage_asset(mode, update_info)
    release_url = str(update_info.get("release_url") or f"https://github.com/{REPO_SLUG}/releases/latest")

    def emit_phase(
        phase: str,
        message: str,
        *,
        progress: Optional[float] = None,
        indeterminate: bool = True,
    ) -> None:
        if on_detail:
            on_detail(
                {
                    "phase": phase,
                    "message": message,
                    "progress": progress,
                    "indeterminate": indeterminate,
                }
            )
        if on_progress:
            on_progress(message)

    if mode == "git_checkout":
        repo_dir = Path(info["repo_dir"])
        emit_phase("installing", "Pulling latest update…", progress=None, indeterminate=True)
        res = subprocess.run(
            ["git", "-C", str(repo_dir), "pull", "--ff-only"],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or res.stdout.strip() or "git pull failed")

        desktop_icns = Path.home() / "Desktop" / "Attendance.app" / "Contents" / "Resources" / "applet.icns"
        src_icns = repo_dir / "assets" / "icon.icns"
        if desktop_icns.parent.is_dir() and src_icns.is_file():
            try:
                shutil.copy2(src_icns, desktop_icns)
            except Exception:
                pass
        return {"status": "updated_git", "message": "Updated! Reopen Attendance to use the new version."}

    if not asset_url or not is_allowed_download_url(asset_url):
        webbrowser.open(release_url)
        return {"status": "opened_browser", "message": "Opened release page in browser."}

    if mode == "macos_app":
        app_path = Path(info["app_path"])
        if not _is_readonly_macos_mount(app_path) and _is_dir_writable(app_path.parent):
            staged = stage_update(
                update_info,
                on_progress=on_progress,
                install_info=info,
                on_detail=on_detail,
            )
            emit_phase("restarting", "Restarting Attendance…", progress=1.0, indeterminate=False)
            return commit_staged_update(staged, relaunch=True)

        tmp_dir = Path(tempfile.mkdtemp(prefix="xmum-update-"))
        dmg_path = tmp_dir / "XMUM-Attendance-macOS.dmg"
        emit_phase("connecting", "Connecting to GitHub…", progress=0.0, indeterminate=True)
        try:
            _download_file(
                asset_url,
                dmg_path,
                on_progress=on_progress,
                on_detail=on_detail,
                expected_sha256=str(update_info.get("asset_sha256") or "").strip().lower(),
            )
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
        subprocess.run(["open", str(dmg_path)], check=False)
        if _is_readonly_macos_mount(app_path):
            return {"status": "manual_dmg", "message": "Drag Attendance.app to Applications first so 1-click updates work."}
        return {"status": "manual_dmg", "message": "Opened installer DMG. Drag Attendance.app to Applications."}

    if mode in ("windows_exe", "windows_onedir"):
        staged = stage_update(
            update_info,
            on_progress=on_progress,
            install_info=info,
            on_detail=on_detail,
        )
        if staged.get("status") != "staged":
            webbrowser.open(release_url)
            return {"status": "opened_browser", "message": "Opened download page in browser."}
        emit_phase("restarting", "Restarting with new version…", progress=1.0, indeterminate=False)
        return commit_staged_update(staged, relaunch=True)

    webbrowser.open(release_url)
    return {"status": "opened_browser", "message": "Opened download page in browser."}


def detect_install_location_prompt(
    install_info: Optional[Dict[str, Any]] = None,
    *,
    home_dir: Optional[Path] = None,
    local_appdata: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Suggest moving a packaged app out of DMG/Downloads into Applications or LocalAppData."""
    info = install_info or detect_install_mode()
    mode = info.get("mode", "manual")
    home = (home_dir or Path.home()).resolve()

    if mode == "macos_app":
        raw_path = Path(info["app_path"])
        try:
            app_path = raw_path.resolve()
        except Exception:
            app_path = raw_path
        raw_str = str(raw_path)
        raw_posix = raw_path.as_posix()
        app_posix = app_path.as_posix()
        norm_lower = f"{raw_posix} {app_posix}".lower()
        apps_sys = Path("/Applications")
        apps_user = home / "Applications"
        try:
            in_apps = (
                app_path.parent == apps_sys
                or raw_path.parent == apps_sys
                or app_path.parent == apps_user
            )
        except Exception:
            in_apps = False
        if in_apps:
            return None
        from_dmg = raw_posix.startswith("/Volumes/") or app_posix.startswith("/Volumes/")
        from_transloc = "apptranslocation" in norm_lower
        from_downloads = (home / "Downloads") in app_path.parents
        from_desktop = (home / "Desktop") in app_path.parents
        if not (from_dmg or from_transloc or from_downloads or from_desktop):
            return None
        target_dir = apps_sys if os.access(apps_sys, os.W_OK) else apps_user
        return {
            "kind": "macos_move_apps",
            "state": "ready",
            "headline": "Move to Applications",
            "note": (
                "Running from disk image — move to Applications for automatic updates."
                if from_dmg
                else "Move out of Downloads so automatic updates and shortcuts stay intact."
            ),
            "ctaLabel": "Move now",
            "targetDir": str(target_dir),
            "sourcePath": raw_str,
        }

    if mode in ("windows_exe", "windows_onedir"):
        exe_path = Path(info["exe_path"])
        app_dir = Path(info.get("app_dir") or exe_path.parent)
        base_str = local_appdata if local_appdata is not None else (os.environ.get("LOCALAPPDATA") or str(home / "AppData" / "Local"))
        target_dir = Path(base_str) / "XMUM-Attendance"
        try:
            if str(app_dir).lower() == str(target_dir).lower():
                return None
        except Exception:
            pass
        parts_low = [p.lower() for p in exe_path.parts]
        in_temp_or_dl = any(seg in ("downloads", "desktop", "temp", "tmp") for seg in parts_low)
        if not in_temp_or_dl:
            return None
        return {
            "kind": "windows_install_local",
            "state": "ready",
            "headline": "Install to Start Menu & Desktop",
            "note": "Moves Attendance out of Downloads and adds Start Menu + Desktop shortcuts.",
            "ctaLabel": "Install",
            "targetDir": str(target_dir),
            "sourcePath": str(app_dir if mode == "windows_onedir" else exe_path),
        }

    return None


def install_app_to_standard_location(
    install_info: Optional[Dict[str, Any]] = None,
    *,
    home_dir: Optional[Path] = None,
    local_appdata: Optional[str] = None,
    pid: Optional[int] = None,
) -> Dict[str, Any]:
    """Copy/move the running packaged app into Applications (macOS) or LocalAppData + shortcuts (Windows)."""
    info = install_info or detect_install_mode()
    prompt = detect_install_location_prompt(info, home_dir=home_dir, local_appdata=local_appdata)
    if not prompt:
        return {"status": "already_installed", "message": "Already installed in standard location."}

    home = (home_dir or Path.home()).resolve()
    target_pid = int(pid if pid is not None else os.getpid())
    kind = prompt["kind"]

    if kind == "macos_move_apps":
        app_path = Path(info["app_path"]).resolve()
        target_dir = Path(prompt["targetDir"])
        target_dir.mkdir(parents=True, exist_ok=True)
        target_app = target_dir / "Attendance.app"
        backup_app = target_dir / ".Attendance.app.prev"

        tmp_dir = Path(tempfile.mkdtemp(prefix="xmum-move-"))
        staged_app = tmp_dir / "Attendance.app"
        try:
            subprocess.run(["ditto", str(app_path), str(staged_app)], check=True)
            subprocess.run(["xattr", "-cr", str(staged_app)], check=False)
            _verify_macos_app_bundle(staged_app)
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

        can_remove_src = (
            not _is_readonly_macos_mount(app_path)
            and ((home / "Downloads") in app_path.parents or (home / "Desktop") in app_path.parents)
        )
        rm_src_line = f"  rm -rf {shlex.quote(str(app_path))}\n" if can_remove_src else ""
        move_script = tmp_dir / "move.sh"
        move_script.write_text(
            "#!/bin/sh\n"
            f"PID={target_pid}\n"
            "while kill -0 \"$PID\" 2>/dev/null; do sleep 0.2; done\n"
            f"TARGET={shlex.quote(str(target_app))}\n"
            f"STAGED={shlex.quote(str(staged_app))}\n"
            f"BACKUP={shlex.quote(str(backup_app))}\n"
            f"STAGE_DIR={shlex.quote(str(tmp_dir))}\n"
            "rm -rf \"$BACKUP\"\n"
            "if [ -e \"$TARGET\" ]; then mv \"$TARGET\" \"$BACKUP\" || { rm -rf \"$STAGE_DIR\"; exit 1; }; fi\n"
            "if mv \"$STAGED\" \"$TARGET\"; then\n"
            "  rm -rf \"$BACKUP\"\n"
            f"{rm_src_line}"
            "  rm -rf \"$STAGE_DIR\"\n"
            "  /System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f \"$TARGET\" >/dev/null 2>&1 || true\n"
            "  open -a \"$TARGET\"\n"
            "else\n"
            "  if [ -e \"$BACKUP\" ]; then rm -rf \"$TARGET\" && mv \"$BACKUP\" \"$TARGET\"; fi\n"
            "  rm -rf \"$STAGE_DIR\"\n"
            "  exit 1\n"
            "fi\n",
            encoding="utf-8",
        )
        os.chmod(move_script, 0o700)
        subprocess.Popen(["/bin/sh", str(move_script)], start_new_session=True)
        return {
            "status": "restarting",
            "targetPath": str(target_app),
            "message": f"Moved to {target_dir.name} — reopening Attendance…",
        }

    if kind == "windows_install_local":
        exe_path = Path(info["exe_path"])
        target_dir = Path(prompt["targetDir"])
        target_exe = target_dir / "XMUM-Attendance-Windows.exe"
        if info.get("mode") == "windows_onedir":
            src_dir = Path(info.get("app_dir") or exe_path.parent)
            target_dir.parent.mkdir(parents=True, exist_ok=True)
            tmp_dir = target_dir.parent / f".{target_dir.name}.tmp"
            old_dir = target_dir.parent / f".{target_dir.name}.old"
            shutil.rmtree(tmp_dir, ignore_errors=True)
            try:
                shutil.copytree(str(src_dir), str(tmp_dir))
                if old_dir.exists():
                    shutil.rmtree(old_dir, ignore_errors=True)
                if target_dir.exists():
                    target_dir.replace(old_dir)
                tmp_dir.replace(target_dir)
                if old_dir.exists():
                    shutil.rmtree(old_dir, ignore_errors=True)
            except Exception:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                if not target_dir.exists() and old_dir.exists():
                    try:
                        old_dir.replace(target_dir)
                    except Exception:
                        pass
                raise
            if not target_exe.is_file():
                target_exe = target_dir / exe_path.name
        else:
            target_dir.mkdir(parents=True, exist_ok=True)
            tmp_copy = target_dir / "XMUM-Attendance-Windows.exe.tmp"
            old_exe = target_dir / "XMUM-Attendance-Windows.exe.old"
            try:
                shutil.copy2(str(exe_path), str(tmp_copy))
                try:
                    tmp_copy.replace(target_exe)
                except PermissionError:
                    if target_exe.is_file():
                        try:
                            if old_exe.exists():
                                old_exe.unlink()
                        except Exception:
                            pass
                        target_exe.replace(old_exe)
                    tmp_copy.replace(target_exe)
            except Exception:
                try:
                    if tmp_copy.exists():
                        tmp_copy.unlink()
                except Exception:
                    pass
                raise

        appdata = os.environ.get("APPDATA") or str(home / "AppData" / "Roaming")
        start_menu_lnk = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "XMUM Attendance.lnk"
        fallback_desktop = home / "Desktop"
        start_menu_lnk.parent.mkdir(parents=True, exist_ok=True)

        ps_cmd = (
            "$ws = New-Object -ComObject WScript.Shell; "
            "$desk = [Environment]::GetFolderPath('Desktop'); "
            "if (-not $desk) { $desk = $env:XMUM_FALLBACK_DESK }; "
            "$desktopLnk = Join-Path $desk 'XMUM Attendance.lnk'; "
            "foreach ($lnkPath in @($env:XMUM_START_LNK, $desktopLnk)) { "
            "try { "
            "$sc = $ws.CreateShortcut($lnkPath); "
            "$sc.TargetPath = $env:XMUM_TARGET_EXE; "
            "$sc.WorkingDirectory = $env:XMUM_TARGET_DIR; "
            "$sc.IconLocation = ($env:XMUM_TARGET_EXE + ',0'); "
            "$sc.Description = 'XMUM Attendance'; "
            "$sc.Save(); "
            "} catch {} }"
        )
        ps_env = dict(os.environ)
        ps_env.update(
            {
                "XMUM_FALLBACK_DESK": str(fallback_desktop),
                "XMUM_START_LNK": str(start_menu_lnk),
                "XMUM_TARGET_EXE": str(target_exe),
                "XMUM_TARGET_DIR": str(target_dir),
            }
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            capture_output=True,
            check=False,
            env=ps_env,
            creationflags=creationflags,
        )
        subprocess.Popen([str(target_exe)], close_fds=True, env=_clean_relaunch_env())
        return {
            "status": "restarting",
            "targetPath": str(target_exe),
            "message": "Installed to Start Menu & Desktop — reopening…",
        }

    return {"status": "already_installed", "message": "No move required."}

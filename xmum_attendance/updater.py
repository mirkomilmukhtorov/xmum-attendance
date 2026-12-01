"""Pure-stdlib GitHub Release update checker and self-updater for Desktop installs."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from . import __version__
from .client import build_ssl_context

REPO_SLUG = "mirkomilmukhtorov/xmum-attendance"
RELEASES_API_URL = f"https://api.github.com/repos/{REPO_SLUG}/releases/latest"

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
        return {"mode": "windows_exe", "exe_path": Path(exe).resolve()}

    repo_root = pkg_dir or Path(__file__).resolve().parent.parent
    if (repo_root / ".git").exists():
        return {"mode": "git_checkout", "repo_dir": repo_root}

    return {"mode": "manual"}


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
) -> Optional[Dict[str, Any]]:
    """Query GitHub latest release and return update metadata if newer version exists."""
    plat = platform or sys.platform
    headers = {
        "User-Agent": f"xmum-attendance/{current_version}",
        "Accept": "application/vnd.github+json",
    }
    fetcher = fetch_fn or _default_fetch_json

    try:
        raw = fetcher(RELEASES_API_URL, headers, timeout)
        if isinstance(raw, tuple):
            status, payload = raw
            if int(status) != 200:
                return None
            data = json.loads(payload.decode("utf-8") if isinstance(payload, (bytes, bytearray)) else str(payload))
        elif isinstance(raw, (bytes, bytearray, str)):
            data = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
        elif isinstance(raw, dict):
            data = raw
        else:
            return None
    except Exception:
        return None

    tag = str(data.get("tag_name") or "").strip()
    if not tag or not is_newer_version(tag, current_version):
        return None

    target_asset = ""
    if plat == "darwin":
        target_asset = "XMUM-Attendance-macOS.dmg"
    elif plat == "win32":
        target_asset = "XMUM-Attendance-Windows.exe"

    asset_url = ""
    asset_name = ""
    if target_asset:
        for asset in data.get("assets") or []:
            if asset.get("name") == target_asset:
                candidate = str(asset.get("browser_download_url") or "")
                if is_allowed_download_url(candidate):
                    asset_url = candidate
                    asset_name = target_asset
                break

    html_url = str(data.get("html_url") or f"https://github.com/{REPO_SLUG}/releases/latest")
    return {
        "version": tag.lstrip("vV"),
        "tag": tag,
        "release_url": html_url,
        "asset_url": asset_url,
        "asset_name": asset_name,
        "notes": str(data.get("body") or ""),
        "preserves_login_note": "Saved login & settings stay preserved.",
    }


def _download_file(url: str, dest: Path, on_progress: Optional[Callable[[str], None]] = None) -> None:
    if not is_allowed_download_url(url):
        raise ValueError(f"Refusing untrusted update URL: {url}")

    req = urllib.request.Request(url, headers={"User-Agent": f"xmum-attendance/{__version__}"}, method="GET")
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=build_ssl_context()),
        _AllowedRedirectHandler(),
    )
    with opener.open(req, timeout=60.0) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        downloaded = 0
        with open(dest, "wb") as fh:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                fh.write(chunk)
                downloaded += len(chunk)
                if on_progress and total > 0:
                    pct = min(100, int((downloaded * 100) / total))
                    on_progress(f"Downloading update... {pct}%")


def apply_update(
    update_info: Dict[str, Any],
    on_progress: Optional[Callable[[str], None]] = None,
    install_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Download and install the new release matching the active installation type."""
    info = install_info or detect_install_mode()
    mode = info.get("mode", "manual")
    asset_url = str(update_info.get("asset_url") or "")
    release_url = str(update_info.get("release_url") or f"https://github.com/{REPO_SLUG}/releases/latest")

    if mode == "git_checkout":
        repo_dir = Path(info["repo_dir"])
        if on_progress:
            on_progress("Pulling latest update...")
        res = subprocess.run(["git", "-C", str(repo_dir), "pull", "--ff-only"], capture_output=True, text=True, check=False)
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
        tmp_dir = Path(tempfile.mkdtemp(prefix="xmum-update-"))
        dmg_path = tmp_dir / "XMUM-Attendance-macOS.dmg"
        mnt_dir = tmp_dir / "mnt"
        staged_app = tmp_dir / "Attendance.app"
        mnt_dir.mkdir(parents=True, exist_ok=True)

        _download_file(asset_url, dmg_path, on_progress=on_progress)

        if on_progress:
            on_progress("Installing macOS update...")
        subprocess.run(["hdiutil", "attach", "-nobrowse", "-quiet", "-mountpoint", str(mnt_dir), str(dmg_path)], check=True)
        try:
            src_app = mnt_dir / "Attendance.app"
            if not src_app.exists():
                raise RuntimeError("Attendance.app not found inside DMG")
            subprocess.run(["ditto", str(src_app), str(staged_app)], check=True)
        finally:
            subprocess.run(["hdiutil", "detach", "-quiet", str(mnt_dir)], check=False)

        subprocess.run(["xattr", "-cr", str(staged_app)], check=False)

        if os.access(app_path.parent, os.W_OK):
            swap_script = tmp_dir / "swap.sh"
            pid = os.getpid()
            swap_script.write_text(
                "#!/bin/sh\n"
                f"PID={pid}\n"
                "while kill -0 \"$PID\" 2>/dev/null; do sleep 0.2; done\n"
                f"rm -rf {shlex.quote(str(app_path))}\n"
                f"mv {shlex.quote(str(staged_app))} {shlex.quote(str(app_path))}\n"
                f"rm -rf {shlex.quote(str(tmp_dir))}\n"
                f"open -a {shlex.quote(str(app_path))}\n",
                encoding="utf-8",
            )
            os.chmod(swap_script, 0o700)
            subprocess.Popen(["/bin/sh", str(swap_script)], start_new_session=True)
            return {"status": "restarting", "message": "Update ready — restarting Attendance..."}

        subprocess.run(["open", str(dmg_path)], check=False)
        if str(app_path).startswith("/Volumes/"):
            return {"status": "manual_dmg", "message": "Drag Attendance.app to Applications first so 1-click updates work."}
        return {"status": "manual_dmg", "message": "Opened installer DMG. Drag Attendance.app to Applications."}

    if mode == "windows_exe":
        exe_path = Path(info["exe_path"])
        tmp_exe = exe_path.with_suffix(".exe.new")
        _download_file(asset_url, tmp_exe, on_progress=on_progress)
        if tmp_exe.stat().st_size < 500_000:
            tmp_exe.unlink(missing_ok=True)
            raise RuntimeError("Downloaded executable appears incomplete.")

        if on_progress:
            on_progress("Restarting with new version...")
        pid = os.getpid()
        bat_path = exe_path.parent / "_xmum_update.bat"
        bat_path.write_text(
            "@echo off\r\n"
            f":wait\r\ntasklist /FI \"PID eq {pid}\" 2>NUL | find \"{pid}\" >NUL\r\n"
            "if not errorlevel 1 (\r\n  timeout /t 1 /nobreak >NUL\r\n  goto wait\r\n)\r\n"
            f"move /Y \"{tmp_exe}\" \"{exe_path}\"\r\n"
            f"start \"\" \"{exe_path}\"\r\n"
            "del \"%~f0\"\r\n",
            encoding="utf-8",
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(["cmd", "/c", str(bat_path)], creationflags=creationflags)
        return {"status": "restarting", "message": "Update ready — restarting Attendance..."}

    webbrowser.open(release_url)
    return {"status": "opened_browser", "message": "Opened download page in browser."}

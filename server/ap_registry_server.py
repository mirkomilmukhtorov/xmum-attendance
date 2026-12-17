"""Pure-stdlib SQLite HTTP server for anonymous XMUM classroom Wi-Fi AP BSSIDs."""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

_ROOM_RE = re.compile(r"^[A-Z0-9#._/\- ]{2,40}$")
_HEX_MAC_RE = re.compile(r"^[0-9a-f]{12}$")
_FORBIDDEN_MACS = {"00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"}
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_VERSION_RE = re.compile(r"^[0-9A-Za-z._-]{1,24}$")
_ALLOWED_PLATFORMS = {"macos", "windows", "ios", "android", "linux"}

MAX_BODY_BYTES = 4096
RATE_WINDOW_SEC = 600.0
POST_LIMIT_PER_WINDOW = 30
GET_LIMIT_PER_WINDOW = 120


def utc_now_iso(now: Optional[_dt.datetime] = None) -> str:
    dt = now or _dt.datetime.now(_dt.timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    else:
        dt = dt.astimezone(_dt.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_install_id(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if not _UUID_RE.match(val):
        raise ValueError("Invalid installId (expected anonymous UUID)")
    return val


def normalize_platform(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if val not in _ALLOWED_PLATFORMS:
        raise ValueError("Invalid platform (expected macos, windows, ios, android, or linux)")
    return val


def normalize_app_version(raw: Any) -> str:
    val = str(raw or "").strip().lstrip("vV")
    if not val:
        return ""
    if not _VERSION_RE.match(val):
        raise ValueError("Invalid appVersion")
    return val


def normalize_room_name(raw: Any) -> str:
    cleaned = re.sub(r"\s+", " ", str(raw or "").strip().upper())
    if not _ROOM_RE.match(cleaned):
        raise ValueError("Invalid roomName (expected 2-40 characters, e.g. A2#G11)")
    return cleaned


def normalize_bssid(raw: Any) -> str:
    text = str(raw or "").strip()
    hex_only = ""
    if ":" in text or "-" in text:
        parts = re.split(r"[:\-]", text)
        if len(parts) == 6 and all(re.fullmatch(r"[0-9a-fA-F]{1,2}", p) for p in parts):
            hex_only = "".join(p.zfill(2).lower() for p in parts)
    if not hex_only:
        hex_only = re.sub(r"[^0-9a-fA-F]", "", text).lower()
    if not _HEX_MAC_RE.match(hex_only):
        raise ValueError("Invalid bssid MAC address")
    mac = ":".join(hex_only[i : i + 2] for i in range(0, 12, 2))
    if mac in _FORBIDDEN_MACS:
        raise ValueError("Invalid broadcast or zero MAC address")
    return mac


class _SlidingWindowLimiter:
    MAX_KEYS = 4096

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: "OrderedDict[Tuple[str, str], Deque[float]]" = OrderedDict()
        self._last_gc = time.monotonic()

    def allow(self, ip: str, bucket: str, limit: int) -> bool:
        now = time.monotonic()
        cutoff = now - RATE_WINDOW_SEC
        key = (ip or "unknown", bucket)
        with self._lock:
            if (now - self._last_gc) >= RATE_WINDOW_SEC:
                stale = [k for k, dq in self._hits.items() if not dq or dq[-1] < cutoff]
                for k in stale:
                    del self._hits[k]
                self._last_gc = now
            q = self._hits.get(key)
            if q is None:
                while len(self._hits) >= self.MAX_KEYS:
                    self._hits.popitem(last=False)
                q = deque()
                self._hits[key] = q
            else:
                self._hits.move_to_end(key)
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            return True


class RoomAPStore:
    """Thread-safe SQLite repository storing anonymous (roomName, bssid) pairs."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS room_aps (
                    room_name TEXT NOT NULL,
                    bssid TEXT NOT NULL,
                    ssid TEXT DEFAULT '',
                    band TEXT DEFAULT '',
                    max_signal_pct INTEGER,
                    seen_count INTEGER NOT NULL DEFAULT 1,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    PRIMARY KEY (room_name, bssid)
                )
                """
            )
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_room_aps_bssid ON room_aps(bssid)")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS active_installs (
                    install_id TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    app_version TEXT NOT NULL DEFAULT '',
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    seen_count INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_active_installs_last_seen ON active_installs(last_seen_at)")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_ap(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "roomName": row["room_name"],
            "bssid": row["bssid"],
            "ssid": row["ssid"] or "",
            "band": row["band"] or "",
            "maxSignalPct": row["max_signal_pct"],
            "seenCount": row["seen_count"],
            "firstSeenAt": row["first_seen_at"],
            "lastSeenAt": row["last_seen_at"],
        }

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(DISTINCT room_name) AS rooms, COUNT(*) AS aps FROM room_aps"
            ).fetchone()
        return {"ok": True, "rooms": int(row["rooms"] or 0), "aps": int(row["aps"] or 0)}

    def heartbeat(
        self,
        install_id: Any,
        platform: Any,
        app_version: Any = "",
        *,
        now: Optional[_dt.datetime] = None,
    ) -> Dict[str, Any]:
        norm_id = normalize_install_id(install_id)
        norm_plat = normalize_platform(platform)
        norm_ver = normalize_app_version(app_version)
        now_iso = utc_now_iso(now)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO active_installs (install_id, platform, app_version, first_seen_at, last_seen_at, seen_count)
                VALUES (?, ?, ?, ?, ?, 1)
                ON CONFLICT(install_id) DO UPDATE SET
                    platform = excluded.platform,
                    app_version = CASE WHEN excluded.app_version != '' THEN excluded.app_version ELSE active_installs.app_version END,
                    last_seen_at = excluded.last_seen_at,
                    seen_count = active_installs.seen_count + 1
                """,
                (norm_id, norm_plat, norm_ver, now_iso, now_iso),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT seen_count FROM active_installs WHERE install_id = ?",
                (norm_id,),
            ).fetchone()
        return {
            "ok": True,
            "platform": norm_plat,
            "appVersion": norm_ver,
            "seenCount": int(row["seen_count"]),
        }

    def usage_stats(self, *, now: Optional[_dt.datetime] = None) -> Dict[str, Any]:
        base = now or _dt.datetime.now(_dt.timezone.utc)
        if base.tzinfo is None:
            base = base.replace(tzinfo=_dt.timezone.utc)
        else:
            base = base.astimezone(_dt.timezone.utc)
        cut_24h = utc_now_iso(base - _dt.timedelta(hours=24))
        cut_7d = utc_now_iso(base - _dt.timedelta(days=7))
        cut_30d = utc_now_iso(base - _dt.timedelta(days=30))

        with self._lock:
            ap_row = self._conn.execute(
                "SELECT COUNT(DISTINCT room_name) AS rooms, COUNT(*) AS aps FROM room_aps"
            ).fetchone()
            counts = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN last_seen_at >= ? THEN 1 ELSE 0 END) AS active_24h,
                    SUM(CASE WHEN last_seen_at >= ? THEN 1 ELSE 0 END) AS active_7d,
                    SUM(CASE WHEN last_seen_at >= ? THEN 1 ELSE 0 END) AS active_30d
                FROM active_installs
                """,
                (cut_24h, cut_7d, cut_30d),
            ).fetchone()
            plat_rows = self._conn.execute(
                """
                SELECT
                    platform,
                    COUNT(*) AS total,
                    SUM(CASE WHEN last_seen_at >= ? THEN 1 ELSE 0 END) AS active_7d
                FROM active_installs
                GROUP BY platform
                ORDER BY total DESC, platform ASC
                """,
                (cut_7d,),
            ).fetchall()
            ver_rows = self._conn.execute(
                """
                SELECT app_version, COUNT(*) AS cnt
                FROM active_installs
                WHERE app_version != ''
                GROUP BY app_version
                ORDER BY cnt DESC, app_version DESC
                """
            ).fetchall()

        by_platform = {str(r["platform"]): int(r["total"] or 0) for r in plat_rows}
        active7d_by_platform = {
            str(r["platform"]): int(r["active_7d"] or 0)
            for r in plat_rows
            if int(r["active_7d"] or 0) > 0
        }
        by_version = {str(r["app_version"]): int(r["cnt"] or 0) for r in ver_rows}

        return {
            "ok": True,
            "rooms": int(ap_row["rooms"] or 0),
            "aps": int(ap_row["aps"] or 0),
            "users": {
                "total": int(counts["total"] or 0),
                "active24h": int(counts["active_24h"] or 0),
                "active7d": int(counts["active_7d"] or 0),
                "active30d": int(counts["active_30d"] or 0),
                "byPlatform": by_platform,
                "active7dByPlatform": active7d_by_platform,
                "byVersion": by_version,
            },
        }

    def report(
        self,
        room_name: Any,
        bssid: Any,
        ssid: Any = "",
        band: Any = "",
        signal_pct: Any = None,
    ) -> Dict[str, Any]:
        norm_room = normalize_room_name(room_name)
        norm_bssid = normalize_bssid(bssid)
        clean_ssid = str(ssid or "").strip()[:64]
        clean_band = str(band or "").strip()[:32]
        sig: Optional[int] = None
        if signal_pct is not None and signal_pct != "":
            try:
                sig_val = int(signal_pct)
                if 0 <= sig_val <= 100:
                    sig = sig_val
            except (TypeError, ValueError):
                pass

        now_iso = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO room_aps (room_name, bssid, ssid, band, max_signal_pct, seen_count, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(room_name, bssid) DO UPDATE SET
                    ssid = CASE WHEN excluded.ssid != '' THEN excluded.ssid ELSE room_aps.ssid END,
                    band = CASE WHEN excluded.band != '' THEN excluded.band ELSE room_aps.band END,
                    max_signal_pct = CASE
                        WHEN excluded.max_signal_pct IS NULL THEN room_aps.max_signal_pct
                        WHEN room_aps.max_signal_pct IS NULL THEN excluded.max_signal_pct
                        ELSE MAX(room_aps.max_signal_pct, excluded.max_signal_pct)
                    END,
                    seen_count = room_aps.seen_count + 1,
                    last_seen_at = excluded.last_seen_at
                """,
                (norm_room, norm_bssid, clean_ssid, clean_band, sig, now_iso, now_iso),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT seen_count FROM room_aps WHERE room_name = ? AND bssid = ?",
                (norm_room, norm_bssid),
            ).fetchone()

        return {
            "ok": True,
            "roomName": norm_room,
            "bssid": norm_bssid,
            "seenCount": int(row["seen_count"]),
        }

    def get_room(self, room_name: Any) -> Dict[str, Any]:
        norm_room = normalize_room_name(room_name)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT room_name, bssid, ssid, band, max_signal_pct, seen_count, first_seen_at, last_seen_at
                FROM room_aps
                WHERE room_name = ?
                ORDER BY seen_count DESC, last_seen_at DESC
                """,
                (norm_room,),
            ).fetchall()
        return {"roomName": norm_room, "aps": [self._row_to_ap(r) for r in rows]}

    def list_rooms(self) -> Dict[str, Any]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT room_name, bssid, ssid, band, max_signal_pct, seen_count, first_seen_at, last_seen_at
                FROM room_aps
                ORDER BY room_name ASC, seen_count DESC
                """
            ).fetchall()
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            ap = self._row_to_ap(r)
            grouped.setdefault(ap["roomName"], []).append(ap)
        return {"rooms": [{"roomName": name, "aps": aps} for name, aps in grouped.items()]}

    def lookup_bssid(self, bssid: Any) -> Dict[str, Any]:
        norm_bssid = normalize_bssid(bssid)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT room_name, bssid, ssid, band, max_signal_pct, seen_count, first_seen_at, last_seen_at
                FROM room_aps
                WHERE bssid = ?
                ORDER BY seen_count DESC, last_seen_at DESC
                """,
                (norm_bssid,),
            ).fetchall()
            if not rows and norm_bssid:
                parts = norm_bssid.split(":")
                base_octet = int(parts[5], 16) & 0xE0
                prefix = ":".join(parts[:5])
                lo = f"{prefix}:{base_octet:02x}"
                hi = f"{prefix}:{(base_octet | 0x1F):02x}"
                rows = self._conn.execute(
                    """
                    SELECT room_name, bssid, ssid, band, max_signal_pct, seen_count, first_seen_at, last_seen_at
                    FROM room_aps
                    WHERE bssid >= ? AND bssid <= ?
                    ORDER BY seen_count DESC, last_seen_at DESC
                    """,
                    (lo, hi),
                ).fetchall()
        return {"bssid": norm_bssid, "matches": [self._row_to_ap(r) for r in rows]}


class _RegistryServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: Tuple[str, int], RequestHandlerClass: Any, store: RoomAPStore) -> None:
        self.store = store
        self.limiter = _SlidingWindowLimiter()
        super().__init__(server_address, RequestHandlerClass)


class RoomAPRequestHandler(BaseHTTPRequestHandler):
    server_version = "XMUM-AP-Registry/1.0"
    timeout = 10

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _client_ip(self) -> str:
        peer = str(self.client_address[0] if self.client_address else "unknown")
        if peer in ("127.0.0.1", "::1"):
            fwd = str(self.headers.get("X-Real-IP") or "").strip()
            if fwd:
                return fwd
        return peer

    def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        srv: _RegistryServer = self.server  # type: ignore[assignment]
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path == "/health":
            self._send_json(200, srv.store.stats())
            return

        if not srv.limiter.allow(self._client_ip(), "GET", GET_LIMIT_PER_WINDOW):
            self._send_json(429, {"error": "Too many requests"})
            return

        if path == "/api/v1/stats":
            self._send_json(200, srv.store.usage_stats())
            return

        if path == "/api/v1/rooms":
            self._send_json(200, srv.store.list_rooms())
            return

        if path.startswith("/api/v1/rooms/"):
            room_raw = urllib.parse.unquote(path[len("/api/v1/rooms/") :])
            try:
                self._send_json(200, srv.store.get_room(room_raw))
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            return

        if path == "/api/v1/lookup":
            qs = urllib.parse.parse_qs(parsed.query)
            bssid_raw = (qs.get("bssid") or [""])[0]
            try:
                self._send_json(200, srv.store.lookup_bssid(bssid_raw))
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        srv: _RegistryServer = self.server  # type: ignore[assignment]
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path not in ("/api/v1/rooms/report", "/api/v1/heartbeat"):
            self._send_json(404, {"error": "Not found"})
            return

        if not srv.limiter.allow(self._client_ip(), "POST", POST_LIMIT_PER_WINDOW):
            self._send_json(429, {"error": "Rate limit exceeded"})
            return

        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"error": "Invalid Content-Length"})
            return

        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_json(413 if length > MAX_BODY_BYTES else 400, {"error": "Invalid body size"})
            return

        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_json(400, {"error": "Invalid JSON"})
            return

        if not isinstance(data, dict):
            self._send_json(400, {"error": "JSON object required"})
            return

        try:
            if parsed.path == "/api/v1/heartbeat":
                res = srv.store.heartbeat(
                    install_id=data.get("installId"),
                    platform=data.get("platform"),
                    app_version=data.get("appVersion", ""),
                )
            else:
                res = srv.store.report(
                    room_name=data.get("roomName"),
                    bssid=data.get("bssid"),
                    ssid=data.get("ssid", ""),
                    band=data.get("band", ""),
                    signal_pct=data.get("signalPct"),
                )
            self._send_json(200, res)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})


def create_server(host: str = "127.0.0.1", port: int = 18443, db_path: str | Path = "./rooms.db") -> _RegistryServer:
    store = RoomAPStore(db_path)
    return _RegistryServer((host, int(port)), RoomAPRequestHandler, store)


def main() -> None:
    host = os.environ.get("XMUM_AP_HOST", "127.0.0.1")
    port = int(os.environ.get("XMUM_AP_PORT", "18443"))
    db_path = os.environ.get("XMUM_AP_DB", "./rooms.db")
    srv = create_server(host=host, port=port, db_path=db_path)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.store.close()
        srv.server_close()


if __name__ == "__main__":
    main()

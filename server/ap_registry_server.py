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
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

_ROOM_RE = re.compile(r"^[A-Z0-9#._/\- ]{2,40}$")
_HEX_MAC_RE = re.compile(r"^[0-9a-f]{12}$")
_FORBIDDEN_MACS = {"00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"}

MAX_BODY_BYTES = 4096
RATE_WINDOW_SEC = 600.0
POST_LIMIT_PER_WINDOW = 30
GET_LIMIT_PER_WINDOW = 120


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_room_name(raw: Any) -> str:
    cleaned = re.sub(r"\s+", " ", str(raw or "").strip().upper())
    if not _ROOM_RE.match(cleaned):
        raise ValueError("Invalid roomName (expected 2-40 characters, e.g. A2#G11)")
    return cleaned


def normalize_bssid(raw: Any) -> str:
    hex_only = re.sub(r"[^0-9a-fA-F]", "", str(raw or "").strip()).lower()
    if not _HEX_MAC_RE.match(hex_only):
        raise ValueError("Invalid bssid MAC address")
    mac = ":".join(hex_only[i : i + 2] for i in range(0, 12, 2))
    if mac in _FORBIDDEN_MACS:
        raise ValueError("Invalid broadcast or zero MAC address")
    return mac


class _SlidingWindowLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: Dict[Tuple[str, str], Deque[float]] = defaultdict(deque)

    def allow(self, ip: str, bucket: str, limit: int) -> bool:
        now = time.monotonic()
        cutoff = now - RATE_WINDOW_SEC
        key = (ip or "unknown", bucket)
        with self._lock:
            q = self._hits[key]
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
        return {"bssid": norm_bssid, "matches": [self._row_to_ap(r) for r in rows]}


class _RegistryServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: Tuple[str, int], RequestHandlerClass: Any, store: RoomAPStore) -> None:
        self.store = store
        self.limiter = _SlidingWindowLimiter()
        super().__init__(server_address, RequestHandlerClass)


class RoomAPRequestHandler(BaseHTTPRequestHandler):
    server_version = "XMUM-AP-Registry/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _client_ip(self) -> str:
        fwd = str(self.headers.get("X-Real-IP") or "").strip()
        if fwd:
            return fwd
        return str(self.client_address[0] if self.client_address else "unknown")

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
        if parsed.path != "/api/v1/rooms/report":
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

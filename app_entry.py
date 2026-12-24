"""PyInstaller & direct execution entry point for XMUM Attendance."""
import os
import sys
import threading


def _kickoff_early_prewarm() -> None:
    """Overlap acad.xmu.edu.my TLS handshake + CoreWLAN load with GUI/WebView imports (~65-160ms saved)."""
    try:
        from xmum_attendance.client import prewarm_acad_early

        prewarm_acad_early()
    except Exception:
        pass
    if sys.platform == "darwin":
        try:
            from xmum_attendance.room_ap import get_current_wifi_info

            get_current_wifi_info()
        except Exception:
            pass


if __name__ == "__main__":
    if sys.platform == "darwin":
        os.environ.setdefault("XMUM_FILE_SECRETS", "1")
    if "--help" not in sys.argv and "-h" not in sys.argv and "--version" not in sys.argv:
        threading.Thread(target=_kickoff_early_prewarm, daemon=True).start()
    from xmum_attendance.app import main

    sys.exit(main())

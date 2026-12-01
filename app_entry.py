"""PyInstaller & direct execution entry point for XMUM Attendance."""
import sys
from xmum_attendance.app import main

if __name__ == "__main__":
    sys.exit(main())

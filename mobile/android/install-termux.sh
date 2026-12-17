#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

echo "Installing XMUM Attendance for Android Termux..."
pkg update -y >/dev/null 2>&1 || true
pkg install -y python curl >/dev/null
pkg install -y termux-api >/dev/null 2>&1 || true

mkdir -p "$HOME/xmum-attendance" "$HOME/.shortcuts"

REPO_RAW="https://raw.githubusercontent.com/mirkomilmukhtorov/xmum-attendance/main"
curl -fsSL "$REPO_RAW/mobile/android/android_checkin.py" -o "$HOME/xmum-attendance/android_checkin.py"
chmod +x "$HOME/xmum-attendance/android_checkin.py"

cat > "$HOME/.shortcuts/XMUM Attendance" <<'SHORTCUT'
#!/data/data/com.termux/files/usr/bin/bash
python "$HOME/xmum-attendance/android_checkin.py"
echo ""
read -r -n 1 -s -p "Press any key to close..." || true
SHORTCUT
chmod +x "$HOME/.shortcuts/XMUM Attendance"

echo ""
echo "Running first-time setup (credentials saved locally with chmod 600)..."
if [ -r /dev/tty ]; then
  python "$HOME/xmum-attendance/android_checkin.py" </dev/tty || true
else
  python "$HOME/xmum-attendance/android_checkin.py" || true
fi

echo ""
echo "Done! Add the Termux:Widget to your Android Home Screen and tap 'XMUM Attendance'."

#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

_XMUM_TMP_SCRIPT=""
_xmum_cleanup() {
  if [ -n "${_XMUM_TMP_SCRIPT:-}" ]; then
    rm -f "$_XMUM_TMP_SCRIPT"
  fi
}
trap _xmum_cleanup EXIT

main() {
  echo "Installing XMUM Attendance for Android Termux..."
  export DEBIAN_FRONTEND=noninteractive
  local dpkg_opts=(-o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold")
  pkg update -y "${dpkg_opts[@]}" </dev/null >/dev/null 2>&1 || true
  pkg install -y "${dpkg_opts[@]}" python curl </dev/null >/dev/null
  pkg install -y "${dpkg_opts[@]}" termux-api </dev/null >/dev/null 2>&1 || true

  mkdir -p "$HOME/xmum-attendance" "$HOME/.shortcuts"

  local repo_raw="https://raw.githubusercontent.com/mirkomilmukhtorov/xmum-attendance/main"
  _XMUM_TMP_SCRIPT="$(mktemp "$HOME/xmum-attendance/android_checkin.py.XXXXXX")"
  curl -fsSL --retry 3 --retry-delay 2 "$repo_raw/mobile/android/android_checkin.py" -o "$_XMUM_TMP_SCRIPT"
  chmod +x "$_XMUM_TMP_SCRIPT"
  mv -f "$_XMUM_TMP_SCRIPT" "$HOME/xmum-attendance/android_checkin.py"
  _XMUM_TMP_SCRIPT=""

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
}

main "$@"

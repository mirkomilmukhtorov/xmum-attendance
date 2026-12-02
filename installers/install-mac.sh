#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="$HOME/.xmum-attendance-app"
DESKTOP_APP="$HOME/Desktop/Attendance.app"
REPO_URL="https://github.com/mirkomilmukhtorov/xmum-attendance.git"

echo "Installing XMUM Attendance for macOS..."
if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is required. Install Xcode Command Line Tools (xcode-select --install) or Homebrew Python." >&2
  exit 1
fi

if [[ -d "$INSTALL_DIR/.git" ]]; then
  git -C "$INSTALL_DIR" pull --ff-only
else
  rm -rf "$INSTALL_DIR"
  git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
fi

PY_BIN="$(command -v python3)"
TMP_SCRIPT="$(mktemp -t xmum-att).applescript"
trap 'rm -f "$TMP_SCRIPT"' EXIT

cat > "$TMP_SCRIPT" <<APPLESCRIPT
property appDir : "$INSTALL_DIR"
property pyBin : "$PY_BIN"

on shellEscape(txt)
	set AppleScript's text item delimiters to "'"
	set parts to text items of txt
	set AppleScript's text item delimiters to "'\\\\''"
	set escapedTxt to parts as string
	set AppleScript's text item delimiters to ""
	return "'" & escapedTxt & "'"
end shellEscape

on run
	set cmd to "cd " & shellEscape(appDir) & " && " & shellEscape(pyBin) & " app_entry.py 2>&1"
	try
		do shell script cmd
	on error errMsg
		display alert "XMUM Attendance" message errMsg as warning
	end try
end run
APPLESCRIPT

rm -rf "$DESKTOP_APP"
osacompile -o "$DESKTOP_APP" "$TMP_SCRIPT"
cp "$INSTALL_DIR/assets/icon.icns" "$DESKTOP_APP/Contents/Resources/applet.icns"

APP_VER="$("$PY_BIN" -c "import sys; sys.path.insert(0, '$INSTALL_DIR'); import xmum_attendance; print(xmum_attendance.__version__)" 2>/dev/null || echo "1.6.0")"
PLIST="$DESKTOP_APP/Contents/Info.plist"
for k_v in \
  "CFBundleIdentifier:com.xmum.attendance" \
  "CFBundleName:Attendance" \
  "CFBundleDisplayName:XMUM Attendance" \
  "CFBundleIconFile:applet" \
  "CFBundleShortVersionString:$APP_VER" \
  "CFBundleVersion:$APP_VER" \
  "LSMinimumSystemVersion:12.0"; do
  K="${k_v%%:*}"
  V="${k_v#*:}"
  /usr/libexec/PlistBuddy -c "Set :$K $V" "$PLIST" 2>/dev/null || \
    /usr/libexec/PlistBuddy -c "Add :$K string $V" "$PLIST"
done

touch "$DESKTOP_APP"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$DESKTOP_APP" >/dev/null 2>&1 || true

echo "Installed $DESKTOP_APP"

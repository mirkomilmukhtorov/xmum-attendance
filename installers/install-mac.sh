#!/usr/bin/env bash
set -euo pipefail

DMG_URL="https://github.com/mirkomilmukhtorov/xmum-attendance/releases/latest/download/XMUM-Attendance-macOS.dmg"
APP_NAME="Attendance.app"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "This installer is for macOS only." >&2
  exit 1
fi

if [[ -w "/Applications" ]]; then
  INSTALL_ROOT="/Applications"
else
  INSTALL_ROOT="$HOME/Applications"
  mkdir -p "$INSTALL_ROOT"
fi
TARGET_APP="$INSTALL_ROOT/$APP_NAME"

TMP_DIR="$(mktemp -d -t xmum-attendance-install)"
DMG_PATH="$TMP_DIR/XMUM-Attendance-macOS.dmg"
MNT_DIR="$TMP_DIR/mnt"
STAGED_APP="$TMP_DIR/$APP_NAME"
mkdir -p "$MNT_DIR"

cleanup() {
  local real_mnt mounts
  real_mnt="$(cd "$MNT_DIR" 2>/dev/null && pwd -P || echo "$MNT_DIR")"
  if [[ -d "$MNT_DIR" ]]; then
    mounts="$(mount 2>/dev/null || true)"
    if grep -qF "on $real_mnt " <<< "$mounts" || grep -qF "on $MNT_DIR " <<< "$mounts"; then
      hdiutil detach -quiet "$real_mnt" >/dev/null 2>&1 || hdiutil detach -force -quiet "$real_mnt" >/dev/null 2>&1 || true
    fi
  fi
  rm -rf "$TMP_DIR" || true
}
trap cleanup EXIT

echo "Downloading latest XMUM Attendance for macOS..."
curl -fL --retry 3 --retry-delay 2 --progress-bar "$DMG_URL" -o "$DMG_PATH"

echo "Mounting installer..."
hdiutil attach -nobrowse -quiet -mountpoint "$MNT_DIR" "$DMG_PATH"

if [[ ! -d "$MNT_DIR/$APP_NAME" ]]; then
  echo "Error: $APP_NAME was not found inside the downloaded DMG." >&2
  exit 1
fi

echo "Installing to $TARGET_APP..."
ditto "$MNT_DIR/$APP_NAME" "$STAGED_APP"
hdiutil detach -quiet "$MNT_DIR" >/dev/null 2>&1 || true
xattr -cr "$STAGED_APP" >/dev/null 2>&1 || true

if pgrep -x "Attendance" >/dev/null 2>&1; then
  osascript -e 'tell application "Attendance" to quit' >/dev/null 2>&1 || true
  sleep 1
  if pgrep -x "Attendance" >/dev/null 2>&1; then
    pkill -TERM -x "Attendance" >/dev/null 2>&1 || true
    sleep 1
  fi
fi

BACKUP_APP="$INSTALL_ROOT/.${APP_NAME}.prev"
rm -rf "$BACKUP_APP"
if [[ -e "$TARGET_APP" ]]; then
  mv "$TARGET_APP" "$BACKUP_APP"
fi
if mv "$STAGED_APP" "$TARGET_APP"; then
  rm -rf "$BACKUP_APP"
else
  if [[ -e "$BACKUP_APP" ]]; then
    rm -rf "$TARGET_APP"
    mv "$BACKUP_APP" "$TARGET_APP"
  fi
  echo "Error: Failed to move $APP_NAME into $INSTALL_ROOT." >&2
  exit 1
fi

xattr -cr "$TARGET_APP" >/dev/null 2>&1 || true
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$TARGET_APP" >/dev/null 2>&1 || true

echo "Installed $TARGET_APP (zero Gatekeeper prompts, auto-updates enabled)."
echo "Opening XMUM Attendance..."
open -a "$TARGET_APP"

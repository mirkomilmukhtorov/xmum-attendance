<p align="center">
  <img src="assets/icon.png" alt="XMUM Attendance Logo" width="120" />
</p>

<h1 align="center">XMUM Attendance</h1>

<p align="center">
  <strong>1-click local classroom attendance check-in for Windows 10/11, macOS, iPhone, and Android.</strong><br/>
  Zero browser CORS issues · 100% local encrypted credentials · Automatic Campus Wi-Fi (<code>Student</code> / <code>Student-5G</code>) &amp; Srun portal sign-in on Desktop.
</p>

<p align="center">
  <strong>👉 Easy Download Page (auto-detects your device, includes desktop QR code for mobile):</strong><br/>
  <a href="https://xmum-att.vercel.app"><strong>https://xmum-att.vercel.app</strong></a>
</p>

---

## Key Features

XMUM's Academic Portal (`acad.xmu.edu.my`) verifies classroom presence via your device's **Campus Wi-Fi IP (`10.x.x.x`)** and blocks third-party web requests with CORS. This suite runs **directly on your own laptop or phone** in class:

- **Campus Wi-Fi Auto-Connect, Background Srun Portal Login, Classroom-AP Locking & Wrong-Student Recovery (`Student` / `Student-5G`):**
  - On **macOS & Windows**, automatically connects to `Student-5G` (802.1X WPA2-Enterprise) or `Student` (Open Wi-Fi + automatic **Srun3000 captive portal** authentication), pinning your current SSID (`Student` stays `Student`, `Student-5G` stays `Student-5G`).
  - **Automatic Background Srun Portal Sign-In & Optional Separate Wi-Fi Password:** Wakes immediately on macOS `SCDynamicStore` (`AirPort`, `CaptiveNetwork`, `IPv4`) events—even while minimized/hidden or when macOS redacts SSID—and authenticates `srun.xmu.edu.my` in the background. If your Campus Wi-Fi (LDAP) password differs from your Academic Portal (CAS) password, save it once under **Account → Campus Wi-Fi password** (defaults to your CAS password when blank; verifies credentials before logging out so a wrong Wi-Fi password never drops an active session).
  - If check-in fails because the Wi-Fi session belongs to **another student** (shared laptop / switched account), automatically forgets the stale Campus Wi-Fi session, re-authenticates with the active student's credentials, and retries check-in cleanly.
  - Skips Wi-Fi toggling when already on the classroom's mapped AP (matching both exact BSSID and same 32-MAC dual-band physical AP block). Otherwise scans nearby campus APs and **locks directly onto the classroom's known BSSID** via native `wlanapi.dll` (Windows) or CoreWLAN (macOS), falling back to multi-pass Wi-Fi refresh (up to 3 passes) if needed.
  - **Zero-Poll Wi-Fi Detection on macOS:** Uses `SCDynamicStore` + `CFRunLoop` event notifications (`AirPort`, `CaptiveNetwork`, `IPv4`) instead of periodic polling.
- **Multi-Day Schedule, Attendance Stats & Offline Cache:**
  - Browse **Yesterday / Today / Tomorrow** (or step ±14 days with a quick **Today** jump pill), complete with **academic week pills (`W1`–`W14`)**, **campus holiday banners**, live class countdowns, and color-coded status badges (`Signed In`, `Open`, `Upcoming`, `Absent`, `Not Open`).
  - **Stats Tab:** Per-course attendance percentages with an **80% threshold marker**, overall average, and exact **safe-skip counts** computed from your semester schedule.
  - **Instant Offline Cache:** Persists sanitized schedule, calendar, and stats locally so your timetable opens immediately even offline.
- **Multi-Account Support:** Save multiple XMUM accounts locally with a launch account chooser, quick switch, inline password update, account deletion, and Back navigation.
- **In-App Open-Attendance Alerts (No Background Daemon):** While the app is open, polls every 8 seconds from **10 minutes before each class** until it ends (rolling seamlessly across back-to-back classes), sleeps deeply between classes, and fires native notifications — with optional auto check-in when already on the classroom AP. Closing the app leaves zero background processes running.
- **Seamless Auto-Updates & One-Click Installers:**
  - **Desktop (macOS & Windows):** Automatically downloads updates in the background, verifies SHA-256 digests, and applies rollback-safe swaps on restart or exit. Offers a 1-click **Move to Applications** (macOS) or **Install to Start Menu & Desktop** (Windows) banner when launched from a DMG or Downloads.
  - **Android:** Built-in **1-tap in-app APK updater** with SHA-256 digest verification and Android `FileProvider` install handoff.
  - **iPhone:** Auto-updates `XMUM-Attendance-Scriptable.js` daily from GitHub Releases while preserving iOS Keychain credentials.
- **Apple Craft Light & Dark Mode UI:** Native `WKWebView` (macOS), WebView2 (Windows) with Tkinter fallback, native Android Material/Apple-styled UI, iOS Scriptable sheet, and a responsive landing page at [`xmum-att.vercel.app`](https://xmum-att.vercel.app).

> **Important:** This tool only works when you are **physically in the classroom** connected to XMUM Campus Wi-Fi (`Student` / `Student-5G`). It does not spoof IPs or locations.

---

## Downloads & Setup

### Windows 10 & Windows 11 (1-Click `.exe`)

1. Download **`XMUM-Attendance-Windows.exe`** from the [**Download Page**](https://xmum-att.vercel.app) or [**Latest Release**](https://github.com/mirkomilmukhtorov/xmum-attendance/releases/latest).
2. Double-click it *(if Windows SmartScreen shows "Windows protected your PC", click **More info → Run anyway** once)*.
3. On first launch from Downloads, click **Install** on the top banner to copy the app into `%LOCALAPPDATA%\XMUM-Attendance\` and create Desktop + Start Menu shortcuts automatically.
4. Sign in once with your XMUM Student ID (`e.g. CST2309001`) and password (encrypted per-user with **Windows DPAPI**). Includes built-in **silent auto-updates**.

---

### macOS (Apple Silicon & Intel, macOS 12+)

**Recommended (10 seconds, zero Gatekeeper warnings — installs the latest packaged `Attendance.app` DMG into `/Applications` or `~/Applications`):**
```bash
curl -fsSL https://xmum-att.vercel.app/mac.sh | bash
```
*(Mirror: `curl -fsSL https://raw.githubusercontent.com/mirkomilmukhtorov/xmum-attendance/main/installers/install-mac.sh | bash`)*

Or download `XMUM-Attendance-macOS.dmg` from the [**Download Page**](https://xmum-att.vercel.app) or [**Releases**](https://github.com/mirkomilmukhtorov/xmum-attendance/releases/latest), open it, and drag `Attendance.app` to `Applications` (or click **Move to Applications** inside the app). Allow **Location Services** once when prompted so `Attendance.app` can read & lock onto classroom Wi-Fi BSSIDs. Includes built-in **silent auto-updates**.

> **Gatekeeper note for manual `.dmg` downloads:** Open-source builds without a paid \$99/yr Apple Developer ID trigger a one-time Gatekeeper warning on macOS Sequoia+. Allow once via **System Settings → Privacy & Security → Open Anyway**, run `xattr -cr /Applications/Attendance.app`, or use the `mac.sh` command above.

---

### iPhone (iOS Scriptable + 2-Step Shortcut)

Open [**https://xmum-att.vercel.app**](https://xmum-att.vercel.app) in Safari on your iPhone (or scan the desktop **Open on Phone** QR code) and tap **Set Up iPhone**:

1. Install [**Scriptable**](https://apps.apple.com/app/scriptable/id1405459188) (free on the App Store) and open it once.
2. Add [**`XMUM Attendance.shortcut`**](https://xmum-att.vercel.app/dl/XMUM%20Attendance.shortcut) — installs `XMUM Attendance.js` into Scriptable, saves your XMUM credentials in **iOS Keychain** (with multi-account switching), and runs check-in.
3. *(Optional)* Add a Home Screen icon via **Shortcuts → ⋯ → Share → Add to Home Screen** (no unsigned Settings profile required; an optional `.mobileconfig` Web Clip remains available on the download page).
   - **Smart AP Check & Multi-Pass Refresh:** Skips Wi-Fi toggles when already on the classroom AP; otherwise cycles Wi-Fi, rechecks the Room AP (up to 3 passes), signs in, verifies, and syncs the room AP.
   - **Interactive Sheet:** View Yesterday / Today / Tomorrow classes, academic calendar weeks/holidays, attendance Stats & safe skips, and switch accounts directly in the sheet.
   - **Auto-Updates:** Updates the Scriptable script automatically from GitHub Releases once per day (or anytime by passing `"update"`) while keeping your iOS Keychain credentials intact.
   - *Tip:* Add a **Shortcuts Automation → Wi-Fi → When I join `Student`** → **Run Shortcut (`XMUM Attendance`)** to check in automatically when entering class.

<details>
<summary>Optional: Build the Shortcut manually (1 compact loop)</summary>

1. **Repeat 3 times**
   1. **Get Network Details** → `Network Name` of `Wi-Fi`
   2. **Get Network Details** → `BSSID` of `Wi-Fi`
   3. **Get Network Details** → `RSSI` of `Wi-Fi`
   4. **Dictionary** → `attempt` = *[Repeat Index]*, `maxAttempts` = `3`, `ssid` = *[Network Name]*, `bssid` = *[BSSID]*, `rssi` = *[RSSI]*
   5. **Run Script (Scriptable)** → `XMUM Attendance`, **Parameter** = *[Dictionary]*, **Run In App: OFF**, **Show When Run: OFF**
   6. **If** *[Script Result]* **is** `REFRESH_WIFI`:
      - **Set Wi-Fi** → `Off` → **Wait** `2 seconds` → **Set Wi-Fi** → `On`
      - **Repeat 12 times**: **Get Network Details** (`Network Name` of `Wi-Fi`) → **If** *[Network Name]* **begins with** `Student` → *(empty)* **Otherwise** → **Wait** `1 second` → **End If** → **End Repeat**
      - **Wait** `2 seconds`
   7. **Otherwise** → **Stop This Shortcut**
   8. **End If**
2. **End Repeat**

</details>

---

### Android (Standalone `.apk` — Recommended)

1. Download **`XMUM-Attendance-Android.apk`** from the [**Download Page**](https://xmum-att.vercel.app) or [**Latest Release**](https://github.com/mirkomilmukhtorov/xmum-attendance/releases/latest).
2. Tap the downloaded APK *(allow **Install unknown apps** for your browser once; if Play Protect asks, tap **More details → Install anyway**)*.
3. Sign in once (encrypted with **Android Keystore AES-256-GCM**, preserved across updates) and tap **Add Widget** inside the app to pin the 1-tap **XMUM Check In** Home Screen widget.
4. Includes multi-account switching, Yesterday/Today/Tomorrow ±14-day schedule, Stats & safe-skip tracker, PIN prompts, Room-AP matching & sync, Light/Dark mode, and **1-tap in-app APK auto-updates**.

<details>
<summary>Alternative: Android Termux CLI + Termux:Widget</summary>

1. Install **Termux** & **Termux:Widget** (from F-Droid or GitHub Releases; optional: **Termux:API** for Room-AP sync & notifications).
2. Open Termux and run:
   ```bash
   curl -fsSL https://xmum-att.vercel.app/termux.sh | bash
   ```
3. Add the **Termux:Widget** shortcut to your Android Home Screen and tap **XMUM Attendance** in class (auto-updates daily or via `--update`).

</details>

---

## CLI / Power Usage (Any OS)

```bash
python3 app_entry.py --cli                    # Run check-in in terminal
python3 app_entry.py --cli --status           # View today's classes without signing in
python3 app_entry.py --cli --status -d tomorrow  # View yesterday / tomorrow / YYYY-MM-DD
python3 app_entry.py --cli --watch            # Watch schedule & notify when attendance opens
python3 app_entry.py --cli --no-wifi-refresh  # Skip AP roam refresh when already on Student Wi-Fi
python3 app_entry.py --cli --no-ap-sync       # Disable anonymous Room-AP sync to VPS
python3 app_entry.py --cli --code 1234        # Submit with lecturer PIN
python3 app_entry.py --cli --reset            # Clear saved credentials
```

---

## Project Architecture

```text
xmum_attendance/
├── _platform.py        # Shared pure-stdlib leaf (paths, atomic JSON, BSSID/MAC, subprocess, time)
├── client.py           # CAS auth, Academic Portal keep-alive HTTP client, stats & badge classifier
├── cas_rsa.py          # XMUM CAS RSA password encryption
├── srun.py             # Srun3000 captive portal login for open 'Student' Wi-Fi
├── wifi.py             # Cross-platform Wi-Fi (Win32 wlanapi.dll, macOS CoreWLAN bridge, BSSID locking)
├── room_ap.py          # Local/remote Room-AP cache, macOS SCDynamicStore observer, live telemetry HUD
├── credentials.py      # Multi-account & optional Wi-Fi password storage (DPAPI / macOS encrypted file store / chmod 600) + offline cache
├── updater.py          # Background staged updates, SHA-256 checks, rollback-safe macOS/Windows swaps
├── notifier.py         # Native desktop notifications & adaptive in-app AttendanceWatcher
├── autorunner.py       # Event-gated CLI --watch runner
├── background.py       # Watch lock & OS scheduler helpers
├── desktop_bridge.py   # Loopback token-authenticated HTTP + SSE bridge for Desktop WebView UI
├── webview_macos.py    # Native macOS WKWebView + NSStatusItem menu bar tray (ctypes ObjC)
├── webview_windows.py  # Native Windows WebView2 window + system tray
├── app.py              # CLI entrypoint + Tkinter fallback GUI
└── ui_assets/          # desktop.html (Apple Craft Light/Dark WebView UI)

mobile/
├── android/
│   ├── xmum-app/       # Native Kotlin Android app (MainActivity, ScheduleCardRenderer, StatsRenderer,
│   │                   #   LoginAccountView, UpdateBannerController, ThemePalette, UiFactory,
│   │                   #   AttendanceClient, CredentialStore, RoomApManager, UpdateChecker, Widget)
│   ├── android_checkin.py  # Standalone Termux Python check-in script
│   └── install-termux.sh   # Termux installer
└── ios/
    ├── XMUM-Attendance-Scriptable.js  # Self-updating iOS Scriptable app + Keychain multi-account store
    └── build_shortcut.py              # Signed iOS Shortcut builder

server/
└── ap_registry_server.py   # Zero-dependency SQLite Room-AP registry & anonymous heartbeat HTTP server

docs/
├── index.html          # Vercel landing page (https://xmum-att.vercel.app)
├── run.html            # iOS launcher redirect page
└── vercel.json         # Clean URLs, shortcut MIME headers, and /dl/* + /mac.sh + /termux.sh redirects

installers/
└── install-mac.sh      # One-line macOS DMG installer into /Applications
```

---

## Security, Privacy & Community Room-AP Registry

- **Credentials never leave your device** except to authenticate directly with `https://cas.xmu.edu.my/lyuapServer/v1/tickets` over HTTPS (encrypted with XMUM CAS's public RSA key), and with Campus Wi-Fi / Srun portal on Desktop.
  - **Windows:** Encrypted per-user with Windows DPAPI (`CryptProtectData`) using atomic writes.
  - **macOS:** Stored locally in a machine-bound encrypted file (`~/.xmum-attendance-secrets.json`, `chmod 600`, zero Keychain prompts across updates) for both Academic Portal and optional separate Campus Wi-Fi passwords.
  - **iOS:** Stored locally in **iOS Keychain**.
  - **Android:** Encrypted locally with **Android Keystore (AES-256-GCM)**, explicitly excluded from Android cloud backup and Device-to-Device transfer via `data_extraction_rules.xml` (`fullBackupContent="false"`). Termux writes `~/.xmum-attendance.env` atomically with `chmod 600`.
  - **Linux:** Stored locally in `~/.xmum-attendance.env` with `chmod 600`.
- **Optional Community Room-AP Registry & Anonymous Usage Counter (`https://xmum-ap.149-118-48-80.sslip.io`):**
  - After a verified classroom sign-in at `≥ 55%` signal, Room-AP sync shares **only** the anonymous classroom name, Wi-Fi AP BSSID, SSID/band, and signal % (`{roomName, bssid, ssid, band, signalPct}`) — **never** your Student ID, password, or identity. Disable anytime via `--no-ap-sync` (CLI) or `syncAp: false` (iOS).
  - Supports both exact BSSID matches and 32-MAC dual-band physical AP hardware-block fallback (plus unpadded macOS/Apple `ether_ntoa` MAC normalization).
  - Once per 24 hours (unless `--no-ap-sync` / `syncAp: false` is set), sends an anonymous active-install heartbeat (`{installId, platform, appVersion}` using a random local UUID) for aggregate stats at `/api/v1/stats`.
- Core Python engine uses pure stdlib (zero third-party runtime dependencies on macOS/Linux/CLI; `pywebview` is bundled only for the Windows WebView2 executable) — every line is auditable in [`xmum_attendance/`](xmum_attendance/) and [`server/`](server/).

---

## Code Signing Policy

Free code signing for Windows releases is provided by [SignPath.io](https://signpath.io), with the certificate from the [SignPath Foundation](https://signpath.org).

- **Scope:** only `XMUM-Attendance-Windows.exe`, built from this repository's source by the public GitHub Actions workflow [`release.yml`](.github/workflows/release.yml) on `v*` tags. No third-party or closed-source binaries are signed.
- **Roles:** Author, Reviewer and Approver: [@mirkomilmukhtorov](https://github.com/mirkomilmukhtorov) (project owner). Every signing request is approved manually.
- **Open source:** licensed under the [MIT License](LICENSE).

### Privacy Policy

This program will not transfer any information to other networked systems unless specifically requested by the user or the person installing or operating it. Specifically:

- Your XMUM Student ID and password are stored only on your device and sent only to the official XMUM CAS / Academic Portal and Campus Wi-Fi (Srun) servers to sign you in.
- The optional Room-AP registry shares only anonymous classroom/AP data, and a once-daily anonymous install heartbeat (random local UUID, platform, app version). Both can be disabled (see above). No Student ID, password, or identity is ever sent.
- The app checks GitHub Releases for updates and downloads them with SHA-256 verification.
- No advertising, analytics, or tracking of any kind is included.

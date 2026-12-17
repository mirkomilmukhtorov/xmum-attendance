<p align="center">
  <img src="assets/icon.png" alt="XMUM Attendance Logo" width="120" />
</p>

<h1 align="center">XMUM Attendance</h1>

<p align="center">
  <strong>1-click local classroom attendance check-in for Windows 10/11, macOS, iPhone, and Android.</strong><br/>
  Zero browser CORS issues · 100% local credentials · Auto-switches to Campus Wi-Fi (<code>Student</code> / <code>Student-5G</code>) on Desktop.
</p>

<p align="center">
  <strong>👉 Easy Download Page (auto-detects your device, no GitHub needed):</strong><br/>
  <a href="https://xmum-att.vercel.app"><strong>https://xmum-att.vercel.app</strong></a>
</p>

---

## Why This Exists

XMUM's Academic Portal (`acad.xmu.edu.my`) verifies classroom presence by checking your device's **Campus Wi-Fi IP (`10.x.x.x`)** and blocks third-party web requests with CORS.  
This app runs **directly on your own laptop or phone** in the classroom:

- **First-Time 802.1X Auto-Connect, Classroom-AP Locking & Wrong-Student Wi-Fi Recovery (`Student` / `Student-5G`):**
  - On **macOS & Windows**, automatically connects to `Student-5G` / `Student` even on first-time setup (provisioning a Windows WPA2-Enterprise PEAP-MSCHAPv2 profile + in-memory EAP credentials via `wlanapi.dll`, or authenticating directly on macOS via CoreWLAN `associateToEnterpriseNetwork` + Keychain).
  - If already connected to Campus Wi-Fi and check-in fails because the Wi-Fi session belongs to **another student** (e.g. shared laptop / switched account), automatically forgets the saved Campus Wi-Fi profile/EAP credentials, re-signs in with the current student's own credentials, and retries check-in cleanly.
  - Skips Wi-Fi toggling when already on the classroom's mapped AP. When on a corridor/hallway AP (or off-campus Wi-Fi), scans nearby campus APs and **locks directly onto the classroom's known BSSID** whenever it is visible in scan range (even down to **1% signal**, with a fast 8-second fallback cap on ultra-weak signals):
    - **Windows 10/11:** Triggers an active `WlanScan` if cached scan misses the room AP, then connects directly to the classroom BSSID via native `wlanapi.dll` (`WlanConnect` + `DOT11_BSSID_LIST`).
    - **macOS 12+:** Scans visible APs via CoreWLAN (`scanForNetworksWithName:error:`) and associates directly to the classroom `CWNetwork` via `associateToEnterpriseNetwork` using your saved XMUM 802.1X login.
  - Automatically falls back to standard multi-pass Wi-Fi refresh (up to 3 passes, excluding any rejected AP) if no known classroom AP is in range or targeted association fails.
- **Yesterday / Today / Tomorrow Schedule View:** Browse past attendance, today's live slots, and tomorrow's upcoming classes & rooms directly inside the app (or via `--date tomorrow`).
- **In-App Open-Attendance Alerts (No Background Daemon):** While the app is open, polls every 8 seconds from **10 minutes before each class** until it ends (rolling seamlessly across back-to-back classes), sleeps deeply between classes, and fires a desktop notification without blindly auto-submitting from a corridor. Closing the app stops watching immediately with zero background processes left running.
- **Saves your CAS login once** securely outside the app bundle (**Windows DPAPI** in `%APPDATA%\XMUM-Attendance\`, **macOS / iOS Keychain**, **Android Keystore AES-256-GCM**, or `chmod 600` in `~/.xmum-attendance.env` on Linux/Termux) — **100% preserved across every app update**.
- **Signs in & verifies** that `acad.xmu.edu.my` actually recorded your attendance (with a PIN prompt if your lecturer sets one).

> **Important:** This tool only works when you are **physically in the classroom** connected to XMUM Campus Wi-Fi (`Student` / `Student-5G`). It does not spoof IPs or locations.

---

## Downloads & Setup

### Windows 10 & Windows 11 (1-Click `.exe`)

1. Download **`XMUM-Attendance-Windows.exe`** from the [**Latest Release**](https://github.com/mirkomilmukhtorov/xmum-attendance/releases/latest).
2. Double-click it *(if Windows SmartScreen shows "Windows protected your PC" because the open-source binary isn't EV-signed, click **More info → Run anyway** once)*.
3. Enter your XMUM Student ID (`e.g. CST2309001`) and CAS password once (encrypted with **Windows DPAPI**).
4. Pin it to your Desktop or Taskbar. In class (or right outside the door), click once — it locks directly onto the classroom's `Student` / `Student-5G` AP when visible, falls back cleanly if needed, and checks you in. Includes built-in **1-click auto-updates**.

---

### macOS (Apple Silicon & Intel, macOS 12+)

**Recommended (zero Gatekeeper warning — installs the latest packaged `Attendance.app` DMG into `/Applications` or `~/Applications` with built-in auto-updates):**
```bash
curl -fsSL https://raw.githubusercontent.com/mirkomilmukhtorov/xmum-attendance/main/installers/install-mac.sh | bash
```
Or download `XMUM-Attendance-macOS.dmg` from the [**Download Page**](https://xmum-att.vercel.app) or [**Releases**](https://github.com/mirkomilmukhtorov/xmum-attendance/releases/latest), open it, and drag `Attendance.app` to `Applications`. Allow **Location Services** once when prompted so `Attendance.app` can read & lock directly onto classroom Wi-Fi BSSIDs. Includes built-in 1-click auto-updates.

> **Why does macOS say `"Attendance" Not Opened` / Unverified Developer for the `.dmg`?**  
> Apple Gatekeeper warns on any app downloaded in a browser unless it is signed & notarized with a paid \$99/year Apple Developer ID certificate. Open-source builds use free ad-hoc signing instead. To allow it once: open **System Settings → Privacy & Security → Open Anyway**, run `xattr -cr /Applications/Attendance.app` in Terminal, or use the `install-mac.sh` command above.

---

### iPhone (iOS Scriptable + Single Self-Installing Shortcut)

Open [**https://xmum-att.vercel.app**](https://xmum-att.vercel.app) in Safari on your iPhone and tap **Set Up iPhone**:

1. Install [**Scriptable**](https://apps.apple.com/app/scriptable/id1405459188) (free on the App Store) and open it once.
2. Add [**`XMUM Attendance.shortcut`**](https://xmum-att.vercel.app/dl/XMUM%20Attendance.shortcut) — one single shortcut installs `XMUM Attendance.js` into Scriptable, saves your XMUM login in **iOS Keychain**, and runs check-in.
3. Add to your Home Screen directly from **Shortcuts → ⋯ → Share → Add to Home Screen** (runs completely in the background with a single native notification) or install the optional Web Clip profile from the download page.
   - **How it works:** Automatically checks if you're already on the classroom's Wi-Fi AP (0 Wi-Fi toggles when matched). If you're on a corridor AP or off Campus Wi-Fi, it cycles Wi-Fi, waits for `Student`, **rechecks the Room AP** (up to 3 passes), signs in, verifies, and syncs the room AP.
   - **Auto-Updates:** Checks GitHub Releases once per day after check-in (or anytime by passing `"update"`) and updates the Scriptable script automatically while keeping your iOS Keychain login preserved.
   - *Tip:* Add a **Shortcuts Automation → Wi-Fi → When I join `Student`** → **Run Shortcut (`XMUM Attendance`)** to auto-run when you walk into class!
   - *Simple fallback:* Running `XMUM Attendance` directly in Scriptable (with no Shortcut parameter) still works anytime without Wi-Fi auto-refresh.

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

### Android (1-Tap Standalone `.apk` — Recommended)

1. Download **`XMUM-Attendance-Android.apk`** from the [**Download Page**](https://xmum-att.vercel.app) or [**Latest Release**](https://github.com/mirkomilmukhtorov/xmum-attendance/releases/latest).
2. Tap the APK to install *(allow **Install unknown apps** for your browser once)*.
3. Open **XMUM Attendance**, sign in once (encrypted with **Android Keystore**, preserved across updates), and optionally add the **XMUM Check In** Home Screen widget. Includes Yesterday/Today/Tomorrow schedule, PIN prompt, Room-AP matching & sync, and built-in update alerts.

<details>
<summary>Alternative: Android Termux CLI + Termux:Widget</summary>

1. Install **Termux** & **Termux:Widget** (from F-Droid or GitHub Releases; optional: **Termux:API** for Room-AP sync).
2. Open Termux and run:
   ```bash
   curl -fsSL https://raw.githubusercontent.com/mirkomilmukhtorov/xmum-attendance/main/mobile/android/install-termux.sh | bash
   ```
3. Add the **Termux:Widget** shortcut to your Android Home Screen and tap **XMUM Attendance** in class (auto-updates daily or via `--update`).

</details>

---

## CLI / Power Usage (Any OS)

```bash
python3 app_entry.py --cli                    # Run in terminal
python3 app_entry.py --cli --status           # View today's classes without signing in
python3 app_entry.py --cli --status -d tomorrow  # View yesterday / tomorrow / YYYY-MM-DD
python3 app_entry.py --cli --watch            # Watch schedule & notify when attendance opens
python3 app_entry.py --cli --no-wifi-refresh  # Skip AP roam refresh when already on Student Wi-Fi
python3 app_entry.py --cli --no-ap-sync       # Disable anonymous Room-AP sync to VPS
python3 app_entry.py --cli --code 1234        # Submit with lecturer PIN
python3 app_entry.py --cli --reset            # Clear saved credentials
```

---

## Security, Privacy & Community Room-AP Registry

- **Credentials never leave your device** except to authenticate directly with `https://cas.xmu.edu.my/lyuapServer/v1/tickets` over HTTPS (using XMUM CAS's public RSA encryption).
  - **Windows:** Password encrypted per-user with Windows DPAPI (`CryptProtectData`).
  - **macOS / iOS:** Stored locally in Apple **Keychain** (`xmum-attendance` on macOS; iOS Keychain on iPhone).
  - **Android:** Encrypted locally with **Android Keystore (AES-256-GCM)** in the standalone app (or `chmod 600` in `~/.xmum-attendance.env` in Termux).
  - **Linux:** Stored locally in `~/.xmum-attendance.env` with `chmod 600`.
- **Optional Community Room-AP Registry & Anonymous Usage Counter (`https://xmum-ap.149-118-48-80.sslip.io`):**
  - After a verified classroom sign-in, Room-AP sync is enabled by default in the app (disable via `--no-ap-sync` in CLI or `syncAp: false` on iOS) and shares **only** the anonymous classroom name, Wi-Fi AP BSSID, SSID/band, and signal % (`{roomName, bssid, ssid, band, signalPct}`) — **never** your Student ID, password, or identity.
  - Once per 24 hours (unless `--no-ap-sync` / `syncAp: false` is set), the app sends an anonymous active-install heartbeat (`{installId, platform, appVersion}` using a random local UUID — **never** your Student ID, password, or IP) so aggregate active install counts can be seen at `/api/v1/stats`.
  - Before check-in, Desktop & Mobile check whether you are already on the classroom's mapped AP. On **Windows & macOS**, if a known classroom AP is visible in scan range (even at very weak 1% signal), the app attempts direct targeted BSSID association first (with an 8s fast fallback on weak signals); new room APs are only *recorded* after a verified check-in at `≥ 55%` signal so weak corridor bleed-through never pollutes the shared map. *(On macOS, grant Location Services once when prompted so `Attendance.app` can read & target Wi-Fi BSSIDs.)*
- Pure Python standard library + zero third-party runtime packages — every line is auditable in [`xmum_attendance/`](xmum_attendance/) and [`server/`](server/).

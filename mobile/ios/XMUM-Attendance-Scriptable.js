// Variables used by Scriptable.
// These must be at the very top of the file. Do not edit.
// icon-color: deep-green; icon-glyph: check-circle;
//
// XMUM 1-Tap Attendance Check-In for iOS Scriptable + Apple Shortcuts
// Runs directly on your iPhone over Campus Wi-Fi (Student / Student-5G) with iOS Keychain credentials.
// Supports Smart Wi-Fi AP Refresh + post-refresh Room-AP Recheck via Apple Shortcuts.

const SCRIPT_VERSION = "1.9.33";
const REPO_SLUG = "mirkomilmukhtorov/xmum-attendance";
const RELEASES_API_URL = `https://api.github.com/repos/${REPO_SLUG}/releases/latest`;
const CAS_BASE = "https://cas.xmu.edu.my/lyuapServer";
const ACAD_BASE = "https://acad.xmu.edu.my";
const SHIRO_CAS_URL = `${ACAD_BASE}/pc/shiro-cas`;
const TRY_LOGIN_URL = `${ACAD_BASE}/pc/tryLoginUserInfo`;
const AP_REGISTRY_URL = "https://xmum-ap.149-118-48-80.sslip.io";
const AP_CACHE_FILENAME = "xmum-attendance-room-aps.json";
const META_FILENAME = "xmum-attendance-meta.json";
const UPDATE_CHECK_INTERVAL_MS = 24 * 60 * 60 * 1000;
const HEARTBEAT_INTERVAL_MS = 24 * 60 * 60 * 1000;
const ALLOWED_UPDATE_HOSTS = new Set([
  "github.com",
  "api.github.com",
  "objects.githubusercontent.com",
  "release-assets.githubusercontent.com",
  "raw.githubusercontent.com",
]);
const MIN_REPORT_SIGNAL_PCT = 55;
const REFRESH_WIFI_TOKEN = "REFRESH_WIFI";
const CAMPUS_SSIDS = new Set(["student", "student-5g", "student 5g"]);
const ROOM_RE = /^[A-Z0-9#._/\- ]{2,40}$/;
const PIN_ERROR_RE = /code|pin|验证码|签到码|口令/i;
const EXPLICIT_CLOSED_RE = /ended|closed|expired|已结束|已关闭|已过期|已停止/i;
const CLOSED_ERROR_RE = /has ended|already ended|attendance ended|ended|closed|expired|not started|not start|not open|not begun|can no longer sign in|no longer sign in|cannot sign in|not applicable|marked this attendance as absent|已结束|考勤已结束|签到已结束|已关闭|已过期|已超时|未开始|未发起|尚未开始|不能再签到|不可签到|标记为缺勤|已停止/i;
const OTHER_STATUS_NA = new Set(["1", "2", "4", "5", "6"]);
const KEY_USER = "xmum_att_user";
const KEY_PASS = "xmum_att_pass";
const KEY_ACCOUNTS = "xmum_att_accounts_v1";
const KEY_PASS_PREFIX = "xmum_att_pass_";
const KEY_SESSION_PREFIX = "xmum_att_sess_v1_";
const KEY_AP_HUD = "xmum_att_ap_hud";
const SESSION_CACHE_TTL_MS = 4 * 60 * 60 * 1000;
const SEMESTER_CACHE_TTL_MS = 14 * 24 * 60 * 60 * 1000;
const OPEN_CLASS_CACHE_TTL_MS = 3 * 60 * 1000;
const UA =
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36";

// ---- Pure JS RSA encryption matching cas.xmu.edu.my ----
const PUBLIC_EXPONENT = "010001";
const MODULUS =
  "00b5eeb166e069920e80bebd1fea4829d3d1f3216f2aabe79b6c47a3c18dcee5fd22c2e7ac519cab59198ece036dcf289ea8201e2a0b9ded307f8fb704136eaeb670286f5ad44e691005ba9ea5af04ada5367cd724b5a26fdb5120cc95b6431604bd219c6b7d83a6f8f24b43918ea988a76f93c333aa5a20991493d4eb1117e7b1";

function createRsaEngine() {
  let P, W;
  const B = 16;
  const R = B;
  const F = 65536;
  const K = F >>> 1;
  const j = F * F;
  const z = F - 1;
  const V = ["0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "a", "b", "c", "d", "e", "f"];
  const H = [0, 32768, 49152, 57344, 61440, 63488, 64512, 65024, 65280, 65408, 65472, 65504, 65520, 65528, 65532, 65534, 65535];
  const G = [0, 1, 3, 7, 15, 31, 63, 127, 255, 511, 1023, 2047, 4095, 8191, 16383, 32767, 65535];
  let U;

  function a(e) {
    P = e;
    W = new Array(P);
    for (let t = 0; t < W.length; t++) W[t] = 0;
    U = new BigIntObj();
    U.digits[0] = 1;
  }

  function BigIntObj(e) {
    this.digits = typeof e === "boolean" && e === true ? null : W.slice(0);
    this.isNeg = false;
  }

  function cloneBigInt(e) {
    const t = new BigIntObj(true);
    t.digits = e.digits.slice(0);
    t.isNeg = e.isNeg;
    return t;
  }

  function reverseStr(e) {
    let t = "";
    for (let n = e.length - 1; n > -1; --n) t += e.charAt(n);
    return t;
  }

  function hexToDigit(e) {
    return e >= 48 && e <= 57 ? e - 48 : e >= 65 && e <= 90 ? 10 + e - 65 : e >= 97 && e <= 122 ? 10 + e - 97 : 0;
  }

  function parseHexChunk(e) {
    let t = 0;
    const n = Math.min(e.length, 4);
    for (let i = 0; i < n; ++i) {
      t <<= 4;
      t |= hexToDigit(e.charCodeAt(i));
    }
    return t;
  }

  function biFromHex(e) {
    const t = new BigIntObj();
    for (let i = e.length, idx = 0; i > 0; i -= 4, ++idx) {
      t.digits[idx] = parseHexChunk(e.substr(Math.max(i - 4, 0), Math.min(i, 4)));
    }
    return t;
  }

  function biAdd(e, t) {
    let n;
    if (e.isNeg !== t.isNeg) {
      t.isNeg = !t.isNeg;
      n = biSubtract(e, t);
      t.isNeg = !t.isNeg;
    } else {
      n = new BigIntObj();
      let i = 0;
      for (let r = 0; r < e.digits.length; ++r) {
        const sum = e.digits[r] + t.digits[r] + i;
        n.digits[r] = sum % F;
        i = Number(sum >= F);
      }
      n.isNeg = e.isNeg;
    }
    return n;
  }

  function biSubtract(e, t) {
    let n;
    if (e.isNeg !== t.isNeg) {
      t.isNeg = !t.isNeg;
      n = biAdd(e, t);
      t.isNeg = !t.isNeg;
    } else {
      n = new BigIntObj();
      let i = 0;
      for (let r = 0; r < e.digits.length; ++r) {
        const diff = e.digits[r] - t.digits[r] + i;
        n.digits[r] = diff % F;
        if (n.digits[r] < 0) n.digits[r] += F;
        i = 0 - Number(diff < 0);
      }
      if (i === -1) {
        i = 0;
        for (let r = 0; r < e.digits.length; ++r) {
          const diff = 0 - n.digits[r] + i;
          n.digits[r] = diff % F;
          if (n.digits[r] < 0) n.digits[r] += F;
          i = 0 - Number(diff < 0);
        }
        n.isNeg = !e.isNeg;
      } else {
        n.isNeg = e.isNeg;
      }
    }
    return n;
  }

  function biHighIndex(e) {
    let t = e.digits.length - 1;
    while (t > 0 && e.digits[t] === 0) --t;
    return t;
  }

  function biNumBits(e) {
    const n = biHighIndex(e);
    let d = e.digits[n];
    const o = (n + 1) * R;
    let t = o;
    for (; t > o - R && (32768 & d) === 0; --t) d <<= 1;
    return t;
  }

  function biMultiply(e, t) {
    const r = new BigIntObj();
    const l = biHighIndex(e);
    const s = biHighIndex(t);
    for (let c = 0; c <= s; ++c) {
      let n = 0;
      let i = c;
      for (let u = 0; u <= l; ++u, ++i) {
        const prod = r.digits[i] + e.digits[u] * t.digits[c] + n;
        r.digits[i] = prod & z;
        n = prod >>> B;
      }
      r.digits[c + l + 1] = n;
    }
    r.isNeg = e.isNeg !== t.isNeg;
    return r;
  }

  function biMultiplyDigit(e, t) {
    const r = new BigIntObj();
    const n = biHighIndex(e);
    let carry = 0;
    for (let l = 0; l <= n; ++l) {
      const i = r.digits[l] + e.digits[l] * t + carry;
      r.digits[l] = i & z;
      carry = i >>> B;
    }
    r.digits[1 + n] = carry;
    return r;
  }

  function arrayCopy(e, t, n, idx, o) {
    const limit = Math.min(t + o, e.length);
    for (let r = t, l = idx; r < limit; ++r, ++l) n[l] = e[r];
  }

  function biShiftLeft(e, t) {
    const n = Math.floor(t / R);
    const out = new BigIntObj();
    arrayCopy(e.digits, 0, out.digits, n, out.digits.length - n);
    const i = t % R;
    const r = R - i;
    for (let l = out.digits.length - 1, s = l - 1; l > 0; --l, --s) {
      out.digits[l] = ((out.digits[l] << i) & z) | ((out.digits[s] & H[i]) >>> r);
    }
    out.digits[0] = (out.digits[0] << i) & z;
    out.isNeg = e.isNeg;
    return out;
  }

  function biShiftRight(e, t) {
    const n = Math.floor(t / R);
    const out = new BigIntObj();
    arrayCopy(e.digits, n, out.digits, 0, e.digits.length - n);
    const i = t % R;
    const r = R - i;
    for (let l = 0, s = l + 1; l < out.digits.length - 1; ++l, ++s) {
      out.digits[l] = (out.digits[l] >>> i) | ((out.digits[s] & G[i]) << r);
    }
    out.digits[out.digits.length - 1] >>>= i;
    out.isNeg = e.isNeg;
    return out;
  }

  function biMultiplyByRadixPower(e, t) {
    const n = new BigIntObj();
    arrayCopy(e.digits, 0, n.digits, t, n.digits.length - t);
    return n;
  }

  function biDivideByRadixPower(e, t) {
    const n = new BigIntObj();
    arrayCopy(e.digits, t, n.digits, 0, n.digits.length - t);
    return n;
  }

  function biModuloByRadixPower(e, t) {
    const n = new BigIntObj();
    arrayCopy(e.digits, 0, n.digits, 0, t);
    return n;
  }

  function biCompare(e, t) {
    if (e.isNeg !== t.isNeg) return 1 - 2 * Number(e.isNeg);
    for (let n = e.digits.length - 1; n >= 0; --n) {
      if (e.digits[n] !== t.digits[n]) {
        return e.isNeg ? 1 - 2 * Number(e.digits[n] > t.digits[n]) : 1 - 2 * Number(e.digits[n] < t.digits[n]);
      }
    }
    return 0;
  }

  function biDivideModulo(e, t) {
    let r = biNumBits(e);
    let l = biNumBits(t);
    const s = t.isNeg;
    if (r < l) {
      if (e.isNeg) {
        const n = cloneBigInt(U);
        n.isNeg = !t.isNeg;
        e.isNeg = false;
        t.isNeg = false;
        const diff = biSubtract(t, e);
        e.isNeg = true;
        t.isNeg = s;
        return [n, diff];
      }
      return [new BigIntObj(), cloneBigInt(e)];
    }
    let n = new BigIntObj();
    let acc = e;
    let c = Math.ceil(l / R) - 1;
    let u = 0;
    while (t.digits[c] < K) {
      t = biShiftLeft(t, 1);
      ++u;
      ++l;
      c = Math.ceil(l / R) - 1;
    }
    acc = biShiftLeft(acc, u);
    r += u;
    const d = Math.ceil(r / R) - 1;
    let p = biMultiplyByRadixPower(t, d - c);
    while (biCompare(acc, p) !== -1) {
      ++n.digits[d - c];
      acc = biSubtract(acc, p);
    }
    for (let m = d; m > c; --m) {
      const w = m >= acc.digits.length ? 0 : acc.digits[m];
      const b = m - 1 >= acc.digits.length ? 0 : acc.digits[m - 1];
      const x = m - 2 >= acc.digits.length ? 0 : acc.digits[m - 2];
      const T = c >= t.digits.length ? 0 : t.digits[c];
      const S = c - 1 >= t.digits.length ? 0 : t.digits[c - 1];
      n.digits[m - c - 1] = w === T ? z : Math.floor((w * F + b) / T);
      let O = n.digits[m - c - 1] * (T * F + S);
      let A = w * j + (b * F + x);
      while (O > A) {
        --n.digits[m - c - 1];
        O = n.digits[m - c - 1] * (T * F + S);
        A = w * F * F + (b * F + x);
      }
      p = biMultiplyByRadixPower(t, m - c - 1);
      acc = biSubtract(acc, biMultiplyDigit(p, n.digits[m - c - 1]));
      if (acc.isNeg) {
        acc = biAdd(acc, p);
        --n.digits[m - c - 1];
      }
    }
    acc = biShiftRight(acc, u);
    n.isNeg = e.isNeg !== s;
    if (e.isNeg) {
      n = s ? biAdd(n, U) : biSubtract(n, U);
      t = biShiftRight(t, u);
      acc = biSubtract(t, acc);
    }
    if (acc.digits[0] === 0 && biHighIndex(acc) === 0) acc.isNeg = false;
    return [n, acc];
  }

  function BarrettMu(e) {
    this.modulus = cloneBigInt(e);
    this.k = biHighIndex(this.modulus) + 1;
    const t = new BigIntObj();
    t.digits[2 * this.k] = 1;
    this.mu = biDivideModulo(t, this.modulus)[0];
    this.bkplus1 = new BigIntObj();
    this.bkplus1.digits[this.k + 1] = 1;
    this.modulo = function (val) {
      const q1 = biDivideByRadixPower(val, this.k - 1);
      const q2 = biMultiply(q1, this.mu);
      const q3 = biDivideByRadixPower(q2, this.k + 1);
      const r1 = biModuloByRadixPower(val, this.k + 1);
      const r2term = biMultiply(q3, this.modulus);
      const r2 = biModuloByRadixPower(r2term, this.k + 1);
      let diff = biSubtract(r1, r2);
      if (diff.isNeg) diff = biAdd(diff, this.bkplus1);
      while (biCompare(diff, this.modulus) >= 0) {
        diff = biSubtract(diff, this.modulus);
      }
      return diff;
    };
    this.multiplyMod = function (x, y) {
      return this.modulo(biMultiply(x, y));
    };
    this.powMod = function (x, y) {
      let res = new BigIntObj();
      res.digits[0] = 1;
      let base = x;
      let exp = y;
      while (true) {
        if ((1 & exp.digits[0]) !== 0) res = this.multiplyMod(res, base);
        exp = biShiftRight(exp, 1);
        if (exp.digits[0] === 0 && biHighIndex(exp) === 0) break;
        base = this.multiplyMod(base, base);
      }
      return res;
    };
  }

  function RSAKeyPair(e, t, n) {
    this.e = biFromHex(e);
    this.d = biFromHex(t);
    this.m = biFromHex(n);
    this.chunkSize = 2 * biHighIndex(this.m);
    this.barrett = new BarrettMu(this.m);
  }

  function biToHexDigit(e) {
    let t = "";
    for (let n = 0; n < 4; ++n) {
      t += V[15 & e];
      e >>>= 4;
    }
    return reverseStr(t);
  }

  function biToHex(e) {
    let t = "";
    const n = biHighIndex(e);
    for (let i = n; i > -1; --i) {
      t += biToHexDigit(e.digits[i]);
    }
    return t;
  }

  function encryptedString(e, t) {
    const n = [];
    const len = t.length;
    let i = 0;
    while (i < len) {
      n[i] = t.charCodeAt(i);
      i++;
    }
    while (n.length % e.chunkSize !== 0) {
      n[i++] = 0;
    }
    let out = "";
    for (i = 0; i < n.length; i += e.chunkSize) {
      const c = new BigIntObj();
      let r = 0;
      let l = i;
      while (l < i + e.chunkSize) {
        c.digits[r] = n[l++];
        c.digits[r] += n[l++] << 8;
        ++r;
      }
      const m = e.barrett.powMod(c, e.e);
      out += biToHex(m) + " ";
    }
    return out.substring(0, out.length - 1);
  }

  a(131);
  return {
    encrypt(text, exponent = PUBLIC_EXPONENT, modulus = MODULUS) {
      a(131);
      const key = new RSAKeyPair(exponent, "", modulus);
      return encryptedString(key, text);
    },
  };
}

const rsaEngine = createRsaEngine();

function encryptCasPassword(password) {
  if (!password) return "";
  return rsaEngine.encrypt(String(password).replace(/\s+/g, ""));
}

// ---- Pure-JS helpers (zero Node dependencies) ----
function toFormBody(obj) {
  return Object.keys(obj)
    .map((k) => `${encodeURIComponent(k)}=${encodeURIComponent(obj[k] == null ? "" : String(obj[k]))}`)
    .join("&");
}

function getMytParts(date = new Date()) {
  const shifted = new Date(date.getTime() + 8 * 3600 * 1000);
  const y = shifted.getUTCFullYear();
  const m = String(shifted.getUTCMonth() + 1).padStart(2, "0");
  const d = String(shifted.getUTCDate()).padStart(2, "0");
  const hh = String(shifted.getUTCHours()).padStart(2, "0");
  const mm = String(shifted.getUTCMinutes()).padStart(2, "0");
  return { dateISO: `${y}-${m}-${d}`, timeHHMM: `${hh}:${mm}`, year: y, month: Number(m) };
}

function inferSemesterId(date = new Date()) {
  const { year, month } = getMytParts(date);
  if (month >= 9) return `${year}/09`;
  if (month === 1) return `${year - 1}/09`;
  if (month <= 3) return `${year}/02`;
  return `${year}/04`;
}

function getStatusCode(row) {
  if (!row) return "";
  const a = String(row.attendanceStatus == null ? "" : row.attendanceStatus).trim();
  const s = String(row.signInStatus == null ? "" : row.signInStatus).trim();
  if (a === "1" || s === "1") return "1";
  if (a !== "") return a;
  return s;
}

function isTruthyFlag(val) {
  if (typeof val === "boolean") return val;
  if (typeof val === "number") return val !== 0;
  const s = String(val == null ? "" : val).trim().toLowerCase();
  return s === "1" || s === "true" || s === "yes" || s === "y";
}

function isNotApplicable(row) {
  if (!row) return false;
  if (getStatusCode(row) === "2") return true;
  if (isTruthyFlag(row.notEnrolled)) return true;
  return OTHER_STATUS_NA.has(String(row.studentOtherStatus == null ? "" : row.studentOtherStatus).trim());
}

function isOnLeave(row) {
  if (!row || isSignedIn(row)) return false;
  return String(row.studentOtherStatus == null ? "" : row.studentOtherStatus).trim() === "3";
}

function isAttendanceClosed(row) {
  if (!row) return false;
  if (String(row.studentCourseSign == null ? "" : row.studentCourseSign).trim() === "2") return true;
  return isTruthyFlag(row.isEnd);
}

function isClassTimeEnded(row, nowParts = null) {
  if (!row) return false;
  if (String(row.backGroundColor == null ? "" : row.backGroundColor).trim() === "2") return true;

  const arrangeDate = String(row.arrangeDate || "").trim().slice(0, 10);
  if (!nowParts && !arrangeDate) return false;

  const parts = nowParts || getMytParts();
  const refDate = String((parts && parts.dateISO) || "").trim().slice(0, 10);
  const refHHMM = String((parts && parts.timeHHMM) || "").trim();

  if (arrangeDate && refDate) {
    if (arrangeDate < refDate) return true;
    if (arrangeDate > refDate) return false;
  }

  const endM = toMinutes(row.endClassTime || row.endTime);
  const nowM = toMinutes(refHHMM);
  if (endM >= 0 && nowM >= 0 && nowM > endM) return true;
  return false;
}

function isClassEnded(row, nowParts = null) {
  if (!row) return false;
  if (isAttendanceClosed(row)) return true;
  return isClassTimeEnded(row, nowParts);
}

function isClosedOrEndedError(msg) {
  const s = String(msg || "").trim();
  if (!s) return false;
  if (PIN_ERROR_RE.test(s) && !EXPLICIT_CLOSED_RE.test(s)) return false;
  return CLOSED_ERROR_RE.test(s);
}

function isOpenForStudent(row, nowParts = null) {
  if (!row || !row.settingId) return false;
  const st = getStatusCode(row);
  if (st === "1" || st === "2") return false;
  if (isNotApplicable(row) || isOnLeave(row)) return false;
  if (isTruthyFlag(row.teacherMarkedAbsentLocked)) return false;
  if (isClassEnded(row, nowParts)) return false;
  if (
    st === "" &&
    (String(row.backGroundColor == null ? "" : row.backGroundColor).trim() !== "" ||
      String(row.studentCourseSign == null ? "" : row.studentCourseSign).trim() !== "" ||
      String(row.attendanceStatusName == null ? "" : row.attendanceStatusName).trim() !== "")
  ) {
    return false;
  }
  const arrangeDate = String(row.arrangeDate || "").trim().slice(0, 10);
  if (arrangeDate) {
    const parts = nowParts || getMytParts();
    const refDate = String((parts && parts.dateISO) || "").trim().slice(0, 10);
    if (refDate && arrangeDate > refDate) return false;
  }
  return true;
}

function prioritizeOpenClasses(openClasses, nowTimeHHMM = null) {
  const items = Array.isArray(openClasses) ? openClasses.slice() : [];
  if (items.length <= 1) return items;
  const refHHMM = nowTimeHHMM || getMytParts().timeHHMM;
  const nowM = toMinutes(refHHMM);
  if (nowM < 0) return items;

  const rankOf = (cls, idx) => {
    const startM = toMinutes(cls && (cls.startClassTime || cls.startTime));
    const endM = toMinutes(cls && (cls.endClassTime || cls.endTime));
    if (startM >= 0 && endM >= 0) {
      if (startM <= nowM && nowM <= endM) return [0, -startM, idx];
      if (nowM < startM) return [1, startM, idx];
      return [2, -endM, idx];
    }
    return [3, 0, idx];
  };

  return items
    .map((cls, idx) => ({ cls, key: rankOf(cls, idx) }))
    .sort((a, b) => a.key[0] - b.key[0] || a.key[1] - b.key[1] || a.key[2] - b.key[2])
    .map((x) => x.cls);
}

function isSignedIn(row) {
  return getStatusCode(row) === "1";
}

function toMinutes(hhmm) {
  const m = /^(\d{1,2}):(\d{2})/.exec(String(hhmm || "").trim());
  return m ? Number(m[1]) * 60 + Number(m[2]) : -1;
}

function isClassActiveNow(cls, nowTimeHHMM) {
  const nowM = toMinutes(nowTimeHHMM);
  const startM = toMinutes(cls && (cls.startClassTime || cls.startTime));
  const endM = toMinutes(cls && (cls.endClassTime || cls.endTime));
  if (nowM < 0 || startM < 0 || endM < 0) return false;
  return nowM >= startM - 5 && nowM <= endM + 5;
}

// ---- Smart Wi-Fi AP matching & Shortcut parameter helpers ----
function isCampusSsid(ssid) {
  return CAMPUS_SSIDS.has(String(ssid == null ? "" : ssid).trim().toLowerCase());
}

function normalizeRoomName(raw) {
  const cleaned = String(raw == null ? "" : raw).trim().toUpperCase().replace(/\s+/g, " ");
  return ROOM_RE.test(cleaned) ? cleaned : "";
}

function normalizeBssid(raw) {
  const text = String(raw == null ? "" : raw).trim();
  if (!text || /redacted/i.test(text)) return "";
  const parts = text.split(/[:-]/);
  let hexOnly = "";
  if (parts.length === 6 && parts.every((p) => /^[0-9a-fA-F]{1,2}$/.test(p.trim()))) {
    hexOnly = parts.map((p) => p.trim().padStart(2, "0").toLowerCase()).join("");
  } else {
    hexOnly = text.replace(/[^0-9a-fA-F]/g, "").toLowerCase();
  }
  if (!/^[0-9a-f]{12}$/.test(hexOnly)) return "";
  const mac = hexOnly.match(/.{2}/g).join(":");
  if (mac === "00:00:00:00:00:00" || mac === "ff:ff:ff:ff:ff:ff") return "";
  return mac;
}

function rssiToSignalPct(rssi, explicitPct = null) {
  if (explicitPct != null && String(explicitPct).trim() !== "") {
    const pctNum = Number(String(explicitPct).replace(/[^0-9.\-]/g, ""));
    if (Number.isFinite(pctNum) && pctNum >= 0 && pctNum <= 100) {
      return Math.round(pctNum);
    }
  }
  if (rssi == null || String(rssi).trim() === "") return null;
  const m = /-?\d+(?:\.\d+)?/.exec(String(rssi).trim());
  if (!m) return null;
  const dbm = Number(m[0]);
  // Valid Wi-Fi RSSI is negative dBm (iOS reports 0 or empty when disconnected).
  if (!Number.isFinite(dbm) || dbm >= 0 || dbm < -120) return null;
  return Math.max(0, Math.min(100, Math.round(2 * (dbm + 100))));
}

function inferWifiBand(band, channel, ssid) {
  const cleanBand = String(band == null ? "" : band).trim();
  if (cleanBand) return cleanBand.slice(0, 32);
  if (channel != null && String(channel).trim() !== "") {
    const m = /\d+/.exec(String(channel));
    if (m) {
      const ch = Number(m[0]);
      if (ch >= 1 && ch <= 14) return "2.4 GHz";
      if (ch >= 32 && ch <= 177) return "5 GHz";
    }
  }
  if (/5g/i.test(String(ssid || ""))) return "5 GHz";
  return "";
}

function parseBoolOption(val, defaultVal) {
  if (val == null || val === "") return defaultVal;
  if (typeof val === "boolean") return val;
  if (typeof val === "number") return val !== 0;
  const s = String(val).trim().toLowerCase();
  if (["false", "0", "no", "off"].indexOf(s) >= 0) return false;
  if (["true", "1", "yes", "on"].indexOf(s) >= 0) return true;
  return defaultVal;
}

function parseRssiDbm(rssi) {
  if (rssi == null || String(rssi).trim() === "") return null;
  const m = /-?\d+(?:\.\d+)?/.exec(String(rssi).trim());
  if (!m) return null;
  const dbm = Number(m[0]);
  if (!Number.isFinite(dbm) || dbm >= 0 || dbm < -120) return null;
  return Math.round(dbm);
}

function parsePositiveInt(val, defaultVal, { min = 1, max = 10 } = {}) {
  if (val == null || String(val).trim() === "") return defaultVal;
  const n = Number(String(val).trim());
  if (!Number.isFinite(n)) return defaultVal;
  return Math.max(min, Math.min(max, Math.round(n)));
}

function parseShortcutParam(raw) {
  const base = {
    mode: "checkin",
    attempt: 1,
    maxAttempts: 1,
    reset: false,
    pin: "",
    ssid: "",
    bssid: "",
    band: "",
    rssiDbm: null,
    signalPct: null,
    syncAp: true,
    showAp: false,
    shortcutNotifies: false,
    fromHome: false,
    hudToggle: "",
    registryUrl: AP_REGISTRY_URL,
  };
  if (raw == null) return base;

  let obj = null;
  if (typeof raw === "object" && !Array.isArray(raw)) {
    obj = raw;
  } else {
    const text = String(raw).trim();
    if (!text) return base;
    if (text.startsWith("{") && text.endsWith("}")) {
      try {
        const parsed = JSON.parse(text);
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) obj = parsed;
      } catch {}
    }
    if (!obj) {
      const lower = text.toLowerCase();
      if (lower === "reset") {
        base.reset = true;
      } else if (lower === "hud-on" || lower === "ap-hud-on") {
        base.hudToggle = "on";
      } else if (lower === "hud-off" || lower === "ap-hud-off") {
        base.hudToggle = "off";
      } else if (lower === "hud" || lower === "radar") {
        base.mode = "hud";
        base.showAp = true;
      } else if (lower === "update" || lower === "self-update") {
        base.mode = "update";
      } else if (lower === "smart" || lower === "loop") {
        base.mode = "smart";
        base.maxAttempts = 2;
      } else if (lower === "home") {
        base.fromHome = true;
      } else if (lower === "checkin" || lower === "refresh_done") {
        base.mode = "checkin";
        base.maxAttempts = 1;
      } else {
        base.pin = text;
      }
      return base;
    }
  }

  const ci = {};
  for (const k of Object.keys(obj)) {
    ci[String(k).trim().toLowerCase()] = obj[k];
  }
  const pick = (...keys) => {
    for (const k of keys) {
      const v = ci[k];
      if (v != null && String(v).trim() !== "") return v;
    }
    return undefined;
  };

  const modeRaw = String(pick("mode", "action") || "").trim().toLowerCase();
  const attemptRaw = pick("attempt", "pass", "try", "index", "repeatindex", "repeat index");
  const maxAttemptsRaw = pick("maxattempts", "max_attempts", "maxtries", "max_tries", "limit");

  base.reset = parseBoolOption(pick("reset"), false) || modeRaw === "reset";
  base.pin = String(pick("pin", "code") || "").trim();
  base.ssid = String(pick("ssid", "network", "networkname", "network name") || "").trim().slice(0, 64);
  base.bssid = normalizeBssid(pick("bssid", "ap", "mac"));
  base.rssiDbm = parseRssiDbm(pick("rssi"));
  base.signalPct = rssiToSignalPct(pick("rssi"), pick("signalpct", "signal_pct", "signal"));
  base.band = inferWifiBand(pick("band"), pick("channel", "channelnumber", "channel number"), base.ssid);
  base.syncAp = parseBoolOption(pick("syncap", "sync_ap", "sync"), true);
  base.showAp = parseBoolOption(pick("showap", "show_ap", "hud", "aphud", "ap_hud"), false);
  base.shortcutNotifies = parseBoolOption(pick("shortcutnotifies", "shortcut_notifies"), false);
  base.fromHome = parseBoolOption(pick("fromhome", "from_home"), false) || String(pick("source") || "").trim().toLowerCase() === "home";
  const customUrl = String(pick("registryurl", "registry_url") || "").trim().replace(/\/+$/, "");
  if (customUrl && /^https?:\/\//i.test(customUrl)) base.registryUrl = customUrl;

  if (modeRaw === "hud-on" || modeRaw === "ap-hud-on") {
    base.hudToggle = "on";
    return base;
  }
  if (modeRaw === "hud-off" || modeRaw === "ap-hud-off") {
    base.hudToggle = "off";
    return base;
  }

  const hasWifiOrAttempt = attemptRaw !== undefined || Boolean(base.ssid || base.bssid || base.signalPct != null);
  if (modeRaw === "hud" || modeRaw === "radar") {
    base.mode = "hud";
    base.showAp = true;
  } else if (modeRaw === "update" || modeRaw === "self-update") {
    base.mode = "update";
  } else if (modeRaw === "smart" || modeRaw === "check" || modeRaw === "loop") {
    base.mode = "smart";
  } else if (modeRaw === "checkin" || modeRaw === "refresh_done") {
    base.mode = "checkin";
  } else {
    base.mode = hasWifiOrAttempt ? "smart" : "checkin";
  }

  base.attempt = parsePositiveInt(attemptRaw, 1, { min: 1, max: 5 });
  const defaultMax = base.mode === "smart" ? (attemptRaw !== undefined ? 3 : 2) : 1;
  base.maxAttempts = parsePositiveInt(maxAttemptsRaw, defaultMax, { min: 1, max: 5 });
  return base;
}

function formatApHudSummary(apMatch, wifi, roomLabel = "") {
  const normRoom = normalizeRoomName(roomLabel || (apMatch && apMatch.roomName) || "");
  const status = (apMatch && apMatch.status) || (isCampusSsid(wifi && wifi.ssid) ? "unknown" : "off_campus");
  let badge = "CAMPUS";
  if (status === "matched") badge = normRoom ? `SAFE (${normRoom})` : "SAFE";
  else if (status === "different_ap") badge = normRoom ? `WRONG AP (${normRoom})` : "WRONG AP";
  else if (status === "off_campus") badge = "OFF CAMPUS";
  else if (status === "unknown") badge = normRoom ? `UNMAPPED (${normRoom})` : "CAMPUS";
  else if (status === "missing_bssid") badge = normRoom ? `NO BSSID (${normRoom})` : "NO BSSID";

  const parts = [badge];
  if (wifi && wifi.ssid) parts.push(wifi.ssid);
  if (wifi && typeof wifi.signalPct === "number") {
    parts.push(typeof wifi.rssiDbm === "number" ? `${wifi.signalPct}% (${wifi.rssiDbm} dBm)` : `${wifi.signalPct}%`);
  }
  if (wifi && wifi.band) parts.push(wifi.band);
  if (wifi && wifi.bssid) parts.push(`AP ${wifi.bssid}`);
  return parts.join(" · ");
}

function parseVersion(tag) {
  const clean = String(tag || "").trim().replace(/^[vV]/, "");
  if (!clean) return [0];
  const parts = [];
  for (const seg of clean.split(".")) {
    const m = /^\d+/.exec(seg);
    if (!m) break;
    parts.push(Number(m[0]));
  }
  return parts.length > 0 ? parts : [0];
}

function isNewerVersion(latest, current) {
  const a = parseVersion(latest);
  const b = parseVersion(current);
  const len = Math.max(a.length, b.length);
  for (let i = 0; i < len; i++) {
    const av = a[i] || 0;
    const bv = b[i] || 0;
    if (av !== bv) return av > bv;
  }
  return false;
}

function isAllowedUpdateUrl(url) {
  const s = String(url || "").trim();
  const m = /^https:\/\/([^/:?#]+)(?::\d+)?(?:[/?#]|$)/i.exec(s);
  if (!m) return false;
  const host = m[1].toLowerCase().replace(/\.$/, "");
  return ALLOWED_UPDATE_HOSTS.has(host) || host.endsWith(".githubusercontent.com");
}

function isValidScriptPayload(code) {
  const text = String(code || "");
  if (text.length < 5000 || text.length > 500000) return false;
  return (
    text.startsWith("// Variables used by Scriptable.") &&
    text.includes("SCRIPT_VERSION") &&
    text.includes("executeAttendanceFlow") &&
    text.includes("encryptCasPassword")
  );
}

function generateUuidV4() {
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
    const r = Math.floor(Math.random() * 16);
    const v = c === "x" ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

function ensureInstallId(meta) {
  const existing = String((meta && meta.installId) || "").trim().toLowerCase();
  if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(existing)) {
    return existing;
  }
  const id = generateUuidV4();
  if (meta && typeof meta === "object") meta.installId = id;
  return id;
}

async function checkAndApplySelfUpdate(deps = {}) {
  const currentVersion = String(deps.currentVersion || SCRIPT_VERSION);
  const force = Boolean(deps.force);
  const nowMs = typeof deps.nowMs === "function" ? deps.nowMs() : Date.now();
  const loadMeta = deps.loadMeta || (() => ({}));
  const saveMeta = deps.saveMeta || (() => {});
  const fetchRelease = deps.fetchRelease || fetchLatestReleaseScriptable;
  const downloadScript = deps.downloadScript || downloadTextScriptable;
  const writeSelfScript = deps.writeSelfScript || writeSelfScriptScriptable;

  const meta = { ...(loadMeta() || {}) };
  const lastCheck = Number(meta.lastUpdateCheckMs) || 0;
  if (!force && lastCheck > 0 && nowMs - lastCheck < UPDATE_CHECK_INTERVAL_MS) {
    return { updated: false, reason: "throttled", currentVersion };
  }
  let rel = null;
  try {
    rel = await fetchRelease(RELEASES_API_URL);
  } catch {
    return { updated: false, reason: "network_error", currentVersion };
  }
  const tag = String((rel && rel.tag_name) || "").trim();
  if (!rel || !tag) {
    return { updated: false, reason: "network_error", currentVersion };
  }
  meta.lastUpdateCheckMs = nowMs;
  saveMeta(meta);
  if (!isNewerVersion(tag, currentVersion)) {
    return { updated: false, reason: "up_to_date", currentVersion, latestTag: tag || `v${currentVersion}` };
  }

  const assets = Array.isArray(rel && rel.assets) ? rel.assets : [];
  const jsAsset = assets.find((a) => a && a.name === "XMUM-Attendance-Scriptable.js");
  const downloadUrl = String((jsAsset && jsAsset.browser_download_url) || "").trim();
  if (!downloadUrl || !isAllowedUpdateUrl(downloadUrl)) {
    return { updated: false, reason: "missing_or_untrusted_asset", currentVersion, latestTag: tag };
  }

  let code = "";
  try {
    code = await downloadScript(downloadUrl);
  } catch {
    return { updated: false, reason: "download_error", currentVersion, latestTag: tag };
  }
  if (!isValidScriptPayload(code)) {
    return { updated: false, reason: "invalid_payload", currentVersion, latestTag: tag };
  }

  const wrote = await writeSelfScript(code);
  if (!wrote) {
    return { updated: false, reason: "write_failed", currentVersion, latestTag: tag };
  }

  const newVer = tag.replace(/^[vV]/, "");
  meta.lastUpdatedTo = newVer;
  meta.lastUpdatedAtMs = nowMs;
  saveMeta(meta);
  return { updated: true, version: newVer, tag, previousVersion: currentVersion };
}

async function sendActiveHeartbeat(deps = {}) {
  if (deps.syncAp === false) {
    return { sent: false, reason: "disabled" };
  }
  const currentVersion = String(deps.currentVersion || SCRIPT_VERSION);
  const force = Boolean(deps.force);
  const nowMs = typeof deps.nowMs === "function" ? deps.nowMs() : Date.now();
  const loadMeta = deps.loadMeta || (() => ({}));
  const saveMeta = deps.saveMeta || (() => {});
  const postHeartbeat = deps.postHeartbeat || postHeartbeatScriptable;
  const registryUrl = deps.registryUrl || AP_REGISTRY_URL;

  const meta = { ...(loadMeta() || {}) };
  const installId = ensureInstallId(meta);
  const lastMs = Number(meta.lastHeartbeatMs) || 0;
  const lastVer = String(meta.lastHeartbeatVersion || "");
  if (!force && lastMs > 0 && nowMs - lastMs < HEARTBEAT_INTERVAL_MS && lastVer === currentVersion) {
    return { sent: false, reason: "throttled", installId };
  }

  const payload = { installId, platform: "ios", appVersion: currentVersion };
  try {
    const res = await postHeartbeat(payload, registryUrl);
    if (res && res.ok) {
      meta.installId = installId;
      meta.lastHeartbeatMs = nowMs;
      meta.lastHeartbeatVersion = currentVersion;
      saveMeta(meta);
      return { sent: true, installId };
    }
  } catch {}
  saveMeta(meta);
  return { sent: false, installId };
}

function sleepMs(ms) {
  const delay = Math.max(0, Number(ms) || 0);
  if (delay === 0) return Promise.resolve();
  if (typeof Timer !== "undefined" && typeof Timer.schedule === "function") {
    return new Promise((resolve) => Timer.schedule(delay, false, resolve));
  }
  if (typeof setTimeout === "function") {
    return new Promise((resolve) => setTimeout(resolve, delay));
  }
  return Promise.resolve();
}

function isRetryableNetworkError(err) {
  if (!err || err.code === "ACAD_INVALID_LOGIN") return false;
  const msg = String(err.message || err || "");
  return /offline|network|timed?\s*out|hostname|could not connect|cannot connect|cannot find host|connection|socket|ssl|tls|reset|abort|lost|wifi|internet|couldn.?t be read|unexpected end/i.test(
    msg
  );
}

async function withNetworkRetry(fn, { attempts = 3, baseDelayMs = 1500, sleepFn = sleepMs } = {}) {
  const total = Math.max(1, Number(attempts) || 1);
  let lastErr;
  for (let i = 0; i < total; i++) {
    try {
      return await fn(i);
    } catch (err) {
      lastErr = err;
      if (!isRetryableNetworkError(err) || i + 1 >= total) throw err;
      await sleepFn(baseDelayMs * (i + 1));
    }
  }
  throw lastErr;
}

function recordLocalRoomApInCache(cache, roomName, wifi) {
  const normRoom = normalizeRoomName(roomName);
  const normBssid = normalizeBssid(wifi && wifi.bssid);
  if (!normRoom || !normBssid) return false;
  const next = cache && typeof cache === "object" ? cache : {};
  if (!Array.isArray(next[normRoom])) next[normRoom] = [];
  const entries = next[normRoom];
  const ssid = String((wifi && wifi.ssid) || "").trim().slice(0, 64);
  const band = String((wifi && wifi.band) || "").trim().slice(0, 32);
  const sig = wifi && typeof wifi.signalPct === "number" ? wifi.signalPct : null;

  for (const entry of entries) {
    if (normalizeBssid(entry && entry.bssid) === normBssid) {
      if (ssid) entry.ssid = ssid;
      if (band) entry.band = band;
      if (sig != null) {
        entry.maxSignalPct = typeof entry.maxSignalPct === "number" ? Math.max(entry.maxSignalPct, sig) : sig;
      }
      entry.seenCount = (Number(entry.seenCount) || 1) + 1;
      return true;
    }
  }
  entries.push({
    roomName: normRoom,
    bssid: normBssid,
    ssid,
    band,
    maxSignalPct: sig,
    seenCount: 1,
  });
  return true;
}

function mergeRemoteRoomApsInCache(cache, roomName, remoteAps) {
  const normRoom = normalizeRoomName(roomName);
  if (!normRoom || !Array.isArray(remoteAps) || remoteAps.length === 0) return false;
  const next = cache && typeof cache === "object" ? cache : {};
  if (!Array.isArray(next[normRoom])) next[normRoom] = [];
  const entries = next[normRoom];
  let changed = false;

  for (const item of remoteAps) {
    const mac = normalizeBssid(item && item.bssid);
    if (!mac) continue;
    const ssid = String((item && item.ssid) || "").trim().slice(0, 64);
    const band = String((item && item.band) || "").trim().slice(0, 32);
    const sig = item && typeof item.maxSignalPct === "number" ? item.maxSignalPct : null;
    const seen = Math.max(1, Number((item && item.seenCount) || 1) || 1);

    const existing = entries.find((e) => normalizeBssid(e && e.bssid) === mac);
    if (existing) {
      if (!existing.ssid && ssid) {
        existing.ssid = ssid;
        changed = true;
      }
      if (!existing.band && band) {
        existing.band = band;
        changed = true;
      }
      if (sig != null && (typeof existing.maxSignalPct !== "number" || sig > existing.maxSignalPct)) {
        existing.maxSignalPct = sig;
        changed = true;
      }
      if (seen > (Number(existing.seenCount) || 1)) {
        existing.seenCount = seen;
        changed = true;
      }
    } else {
      entries.push({
        roomName: normRoom,
        bssid: mac,
        ssid,
        band,
        maxSignalPct: sig,
        seenCount: seen,
      });
      changed = true;
    }
  }
  return changed;
}

function bssidPhysicalApBase(raw) {
  const mac = normalizeBssid(raw);
  if (!mac) return "";
  const parts = mac.split(":");
  const baseOctet = (parseInt(parts[5], 16) & 0xe0).toString(16).padStart(2, "0");
  return `${parts.slice(0, 5).join(":")}:${baseOctet}`;
}

async function checkRoomApMatch(roomName, wifi, deps = {}) {
  const normRoom = normalizeRoomName(roomName);
  const ssid = String((wifi && wifi.ssid) || "").trim();
  const currentBssid = normalizeBssid(wifi && wifi.bssid);

  if (!isCampusSsid(ssid)) {
    return { status: "off_campus", matched: false, bssid: currentBssid, roomName: normRoom };
  }
  if (!currentBssid) {
    return { status: "missing_bssid", matched: false, bssid: "", roomName: normRoom };
  }
  if (!normRoom) {
    return { status: "unknown", matched: false, bssid: currentBssid, roomName: "" };
  }

  const loadCache = deps.loadCache || (() => ({}));
  const saveCache = deps.saveCache || (() => {});
  const fetchRoomAps = deps.fetchRoomAps || fetchRoomApsScriptable;
  const syncAp = deps.syncAp !== false;
  const forceRemote = Boolean(deps.forceRemote);
  const registryUrl = deps.registryUrl || AP_REGISTRY_URL;

  const cache = loadCache() || {};
  const known = new Set();
  const knownBlocks = new Set();
  const otherRoomExact = new Set();
  for (const [rKey, items] of Object.entries(cache)) {
    if (!Array.isArray(items)) continue;
    for (const item of items) {
      const mac = normalizeBssid(item && item.bssid);
      if (!mac) continue;
      if (rKey === normRoom) {
        known.add(mac);
        const blk = bssidPhysicalApBase(mac);
        if (blk) knownBlocks.add(blk);
      } else {
        otherRoomExact.add(mac);
      }
    }
  }
  const curBlock = bssidPhysicalApBase(currentBssid);
  const isMatched = () =>
    known.has(currentBssid) || (Boolean(curBlock) && knownBlocks.has(curBlock) && !otherRoomExact.has(currentBssid));

  if (!forceRemote && isMatched()) {
    return { status: "matched", matched: true, source: "local", bssid: currentBssid, roomName: normRoom, knownCount: known.size };
  }

  if (syncAp) {
    const remoteAps = await fetchRoomAps(normRoom, registryUrl);
    for (const item of Array.isArray(remoteAps) ? remoteAps : []) {
      const mac = normalizeBssid(item && item.bssid);
      if (mac) {
        known.add(mac);
        const blk = bssidPhysicalApBase(mac);
        if (blk) knownBlocks.add(blk);
      }
    }
    const merged = mergeRemoteRoomApsInCache(cache, normRoom, remoteAps);
    if (isMatched()) {
      recordLocalRoomApInCache(cache, normRoom, wifi);
      saveCache(cache);
      return { status: "matched", matched: true, source: "registry", bssid: currentBssid, roomName: normRoom, knownCount: known.size };
    }
    if (merged) {
      saveCache(cache);
    }
  }

  if (known.size === 0) {
    return { status: "unknown", matched: false, bssid: currentBssid, roomName: normRoom, knownCount: 0 };
  }
  return { status: "different_ap", matched: false, bssid: currentBssid, roomName: normRoom, knownCount: known.size };
}

async function reportVerifiedRoomAp(roomName, wifi, deps = {}) {
  const normRoom = normalizeRoomName(roomName);
  const normBssid = normalizeBssid(wifi && wifi.bssid);
  const ssid = String((wifi && wifi.ssid) || "").trim();
  if (!normRoom || !normBssid) {
    return { recordedLocal: false, synced: false, reason: "missing_room_or_bssid" };
  }
  if (ssid && !isCampusSsid(ssid)) {
    return { recordedLocal: false, synced: false, reason: "off_campus_ssid" };
  }
  const sig = wifi && typeof wifi.signalPct === "number" ? wifi.signalPct : null;
  if (sig != null && sig < MIN_REPORT_SIGNAL_PCT) {
    return { recordedLocal: false, synced: false, reason: "weak_signal" };
  }

  const loadCache = deps.loadCache || (() => ({}));
  const saveCache = deps.saveCache || (() => {});
  const postRoomAp = deps.postRoomAp || postRoomApScriptable;
  const syncAp = deps.syncAp !== false;
  const registryUrl = deps.registryUrl || AP_REGISTRY_URL;

  const cache = loadCache() || {};
  recordLocalRoomApInCache(cache, normRoom, wifi);
  saveCache(cache);

  if (!syncAp) {
    return { recordedLocal: true, synced: false, roomName: normRoom, bssid: normBssid };
  }

  const payload = {
    roomName: normRoom,
    bssid: normBssid,
    ssid,
    band: String((wifi && wifi.band) || "").trim(),
  };
  if (sig != null) payload.signalPct = sig;

  const res = await postRoomAp(payload, registryUrl);
  return {
    recordedLocal: true,
    synced: Boolean(res && res.ok),
    roomName: normRoom,
    bssid: normBssid,
  };
}

// ---- Scriptable HTTP & UI runtime ----
function createScriptableJsonStore(filename) {
  return {
    load() {
      try {
        if (typeof FileManager === "undefined") return {};
        const fm = FileManager.local();
        const filePath = fm.joinPath(fm.documentsDirectory(), filename);
        if (!fm.fileExists(filePath)) return {};
        const parsed = JSON.parse(fm.readString(filePath));
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed;
      } catch {}
      return {};
    },
    save(data) {
      try {
        if (typeof FileManager === "undefined") return;
        const fm = FileManager.local();
        const filePath = fm.joinPath(fm.documentsDirectory(), filename);
        fm.writeString(filePath, JSON.stringify(data, null, 2));
      } catch {}
    },
  };
}

function createScriptableApCache() {
  return createScriptableJsonStore(AP_CACHE_FILENAME);
}

async function fetchLatestReleaseScriptable(url = RELEASES_API_URL) {
  if (!isAllowedUpdateUrl(url)) return null;
  const req = new Request(url);
  req.method = "GET";
  req.timeoutInterval = 4;
  req.headers = {
    Accept: "application/vnd.github+json",
    "User-Agent": `xmum-attendance-ios/${SCRIPT_VERSION}`,
  };
  const data = await req.loadJSON();
  const status = (req.response && req.response.statusCode) || 0;
  return status === 200 ? data : null;
}

async function downloadTextScriptable(url) {
  if (!isAllowedUpdateUrl(url)) throw new Error("Untrusted update URL");
  const req = new Request(url);
  req.method = "GET";
  req.timeoutInterval = 12;
  req.headers = { "User-Agent": `xmum-attendance-ios/${SCRIPT_VERSION}` };
  const text = await req.loadString();
  const status = (req.response && req.response.statusCode) || 0;
  const finalUrl = (req.response && req.response.url) || url;
  if (status !== 200 || !isAllowedUpdateUrl(finalUrl)) {
    throw new Error(`Update download failed (HTTP ${status})`);
  }
  return text;
}

function writeSelfScriptScriptable(code) {
  try {
    if (typeof FileManager === "undefined" || typeof module === "undefined" || !module.filename) {
      return false;
    }
    const targetPath = module.filename;
    let fm = FileManager.local();
    try {
      const fmCloud = FileManager.iCloud();
      if (fmCloud && typeof fmCloud.isFileStoredIniCloud === "function" && fmCloud.isFileStoredIniCloud(targetPath)) {
        fm = fmCloud;
      }
    } catch {}
    fm.writeString(targetPath, code);
    return true;
  } catch {
    return false;
  }
}

async function postHeartbeatScriptable(payload, registryUrl = AP_REGISTRY_URL) {
  try {
    const req = new Request(`${registryUrl}/api/v1/heartbeat`);
    req.method = "POST";
    req.timeoutInterval = 3;
    req.headers = {
      "Content-Type": "application/json",
      Accept: "application/json",
      "User-Agent": `xmum-attendance-ios/${SCRIPT_VERSION}`,
    };
    req.body = JSON.stringify(payload);
    const data = await req.loadJSON();
    const status = (req.response && req.response.statusCode) || 0;
    return status === 200 ? { ok: true, data } : { ok: false };
  } catch {
    return { ok: false };
  }
}

async function fetchRoomApsScriptable(roomName, registryUrl = AP_REGISTRY_URL) {
  const normRoom = normalizeRoomName(roomName);
  if (!normRoom) return [];
  try {
    const req = new Request(`${registryUrl}/api/v1/rooms/${encodeURIComponent(normRoom)}`);
    req.method = "GET";
    req.timeoutInterval = 4;
    req.headers = { Accept: "application/json", "User-Agent": "xmum-attendance-ios/1.0" };
    const data = await req.loadJSON();
    const status = (req.response && req.response.statusCode) || 200;
    if (status !== 200 || !data || !Array.isArray(data.aps)) return [];
    return data.aps;
  } catch {
    return [];
  }
}

async function postRoomApScriptable(payload, registryUrl = AP_REGISTRY_URL) {
  try {
    const req = new Request(`${registryUrl}/api/v1/rooms/report`);
    req.method = "POST";
    req.timeoutInterval = 4;
    req.headers = {
      "Content-Type": "application/json",
      Accept: "application/json",
      "User-Agent": "xmum-attendance-ios/1.0",
    };
    req.body = JSON.stringify(payload);
    const data = await req.loadJSON();
    const status = (req.response && req.response.statusCode) || 0;
    return status === 200 ? { ok: true, data } : { ok: false };
  } catch {
    return { ok: false };
  }
}

function absorbResponseCookies(cookieMap, req) {
  const resp = req.response || {};
  const cookies = Array.isArray(resp.cookies) ? resp.cookies : [];
  for (const c of cookies) {
    if (!c || !c.name) continue;
    if (!c.value || c.value === "deleteMe") cookieMap.delete(c.name);
    else cookieMap.set(c.name, c.value);
  }
  const headers = resp.headers || {};
  const setCookieEntries = [];
  for (const k of Object.keys(headers)) {
    if (k.toLowerCase() === "set-cookie") {
      const v = headers[k];
      if (Array.isArray(v)) {
        for (const item of v) setCookieEntries.push(String(item));
      } else if (v) {
        for (const item of String(v).split(/,\s*(?=[^;,\s]+=)/)) setCookieEntries.push(item);
      }
    }
  }
  for (const raw of setCookieEntries) {
    const parts = raw.split(";");
    const kv = parts[0];
    const eq = kv.indexOf("=");
    if (eq <= 0) continue;
    const name = kv.slice(0, eq).trim();
    const val = kv.slice(eq + 1).trim();
    let expired = false;
    for (let i = 1; i < parts.length; i++) {
      const attr = parts[i].trim();
      const m = /^max-age\s*=\s*(-?\d+)/i.exec(attr);
      if (m && parseInt(m[1], 10) <= 0) {
        expired = true;
        break;
      }
    }
    if (expired || !val || val === "deleteMe") cookieMap.delete(name);
    else cookieMap.set(name, val);
  }
}

function buildCookieHeader(cookieMap) {
  const pairs = [];
  for (const [k, v] of cookieMap.entries()) pairs.push(`${k}=${v}`);
  return pairs.join("; ");
}

function createKeychainAccountStore(kc = typeof Keychain !== "undefined" ? Keychain : null) {
  const passKeyFor = (u) => `${KEY_PASS_PREFIX}${u}`;
  const safeGet = (k) => {
    try {
      return kc && kc.contains(k) ? String(kc.get(k) || "") : "";
    } catch {
      return "";
    }
  };
  const safeSet = (k, v) => {
    if (!kc) return;
    try {
      kc.set(k, String(v));
    } catch {}
  };
  const safeRemove = (k) => {
    if (!kc) return;
    try {
      if (kc.contains(k)) kc.remove(k);
    } catch {}
  };

  const readAccounts = () => {
    const out = [];
    const seen = new Set();
    const raw = safeGet(KEY_ACCOUNTS);
    if (raw) {
      try {
        const arr = JSON.parse(raw);
        if (Array.isArray(arr)) {
          for (const item of arr) {
            const u = String(item || "").trim().toUpperCase();
            if (u && !seen.has(u) && safeGet(passKeyFor(u))) {
              seen.add(u);
              out.push(u);
            }
          }
        }
      } catch {}
    }
    const legacyU = safeGet(KEY_USER).trim().toUpperCase();
    const legacyP = safeGet(KEY_PASS);
    if (legacyU && legacyP) {
      if (!safeGet(passKeyFor(legacyU))) {
        safeSet(passKeyFor(legacyU), legacyP);
      }
      if (!seen.has(legacyU)) {
        seen.add(legacyU);
        out.unshift(legacyU);
      }
    }
    return out;
  };

  const writeOrder = (list) => {
    const clean = [];
    const seen = new Set();
    for (const item of list) {
      const u = String(item || "").trim().toUpperCase();
      if (u && !seen.has(u) && safeGet(passKeyFor(u))) {
        seen.add(u);
        clean.push(u);
      }
    }
    if (clean.length === 0) {
      safeRemove(KEY_ACCOUNTS);
      safeRemove(KEY_USER);
      safeRemove(KEY_PASS);
    } else {
      safeSet(KEY_ACCOUNTS, JSON.stringify(clean));
      const active = clean[0];
      const activePass = safeGet(passKeyFor(active));
      if (activePass) {
        safeSet(KEY_USER, active);
        safeSet(KEY_PASS, activePass);
      } else {
        safeRemove(KEY_USER);
        safeRemove(KEY_PASS);
      }
    }
    return clean;
  };

  const listAccounts = () => readAccounts();
  const activeUser = () => {
    const list = readAccounts();
    return list.length > 0 ? list[0] : "";
  };
  const loadAccount = (username) => {
    const u = String(username || "").trim().toUpperCase();
    if (!u) return null;
    const p = safeGet(passKeyFor(u));
    return p ? { username: u, password: p } : null;
  };
  const loadActive = () => {
    const u = activeUser();
    return u ? loadAccount(u) : null;
  };
  const saveAccount = (username, password) => {
    const u = String(username || "").trim().toUpperCase();
    const p = String(password || "");
    if (!u || !p) return null;
    safeSet(passKeyFor(u), p);
    safeRemove(`${KEY_SESSION_PREFIX}${u}`);
    const existing = readAccounts().filter((x) => x !== u);
    writeOrder([u, ...existing]);
    return { username: u, password: p };
  };
  const switchAccount = (username) => {
    const u = String(username || "").trim().toUpperCase();
    const rec = loadAccount(u);
    if (!rec) return null;
    const existing = readAccounts().filter((x) => x !== u);
    writeOrder([u, ...existing]);
    return rec;
  };
  const removeAccount = (username) => {
    const u = String(username || "").trim().toUpperCase();
    if (!u) return listAccounts();
    const prev = readAccounts();
    safeRemove(passKeyFor(u));
    safeRemove(`${KEY_SESSION_PREFIX}${u}`);
    const remaining = prev.filter((x) => x !== u);
    return writeOrder(remaining);
  };

  return {
    listAccounts,
    activeUser,
    loadAccount,
    loadActive,
    saveAccount,
    switchAccount,
    removeAccount,
  };
}

function createSessionCacheStore(kc = typeof Keychain !== "undefined" ? Keychain : null) {
  const keyFor = (u) => `${KEY_SESSION_PREFIX}${String(u || "").trim().toUpperCase()}`;
  const load = (username, nowMs = Date.now(), todayISO = "") => {
    const u = String(username || "").trim().toUpperCase();
    if (!u || !kc) return null;
    try {
      const k = keyFor(u);
      if (!kc.contains(k)) return null;
      const raw = kc.get(k);
      if (!raw) return null;
      const obj = JSON.parse(raw);
      if (!obj || typeof obj !== "object") return null;
      const savedAt = Number(obj.savedAtMs) || 0;
      const semSavedAt = Number(obj.semesterSavedAtMs) || savedAt;
      const authToken = String(obj.authToken || "").trim();
      const semId = String(obj.semesterId || "").trim();
      const sessValid = Boolean(authToken) && savedAt > 0 && nowMs >= savedAt && nowMs - savedAt <= SESSION_CACHE_TTL_MS;
      const semValid = Boolean(semId) && semSavedAt > 0 && nowMs >= semSavedAt && nowMs - semSavedAt <= SEMESTER_CACHE_TTL_MS;
      if (!sessValid && !semValid) return null;
      let session = null;
      let openClass = null;
      if (sessValid) {
        const cookieMap = new Map();
        const ckObj = obj.cookies && typeof obj.cookies === "object" ? obj.cookies : {};
        for (const [ck, cv] of Object.entries(ckObj)) {
          if (ck && cv && cv !== "deleteMe") cookieMap.set(String(ck), String(cv));
        }
        const extraHeaders = obj.extraHeaders && typeof obj.extraHeaders === "object" ? { ...obj.extraHeaders } : {};
        session = { authToken, cookieMap, extraHeaders };
        const oc = obj.openClass;
        const ocSavedAt = Number(obj.openClassSavedAtMs) || 0;
        if (oc && typeof oc === "object" && oc.settingId && ocSavedAt > 0 && nowMs >= ocSavedAt && nowMs - ocSavedAt <= OPEN_CLASS_CACHE_TTL_MS) {
          const ocDate = String(oc.arrangeDate || "").trim().slice(0, 10);
          const refDate = String(todayISO || "").trim().slice(0, 10);
          if (!refDate || !ocDate || ocDate === refDate) {
            openClass = { ...oc };
          }
        }
      }
      return {
        session,
        semesterId: semValid ? semId : "",
        openClass,
        savedAtMs: sessValid ? savedAt : 0,
        semesterSavedAtMs: semValid ? semSavedAt : 0,
      };
    } catch {
      return null;
    }
  };
  const save = (username, session, semesterId = "", nowMs = Date.now(), opts = {}) => {
    const u = String(username || "").trim().toUpperCase();
    if (!u || !kc) return false;
    const token = String((session && session.authToken) || "").trim();
    const semClean = String(semesterId || "").trim();
    const oc = opts && opts.openClass && typeof opts.openClass === "object" && opts.openClass.settingId ? opts.openClass : null;
    const clearOc = Boolean(opts && opts.clearOpenClass);
    if (!token && !semClean && !oc && !clearOc) return false;
    try {
      let payload = { version: 1 };
      try {
        const k = keyFor(u);
        if (kc.contains(k)) {
          const prev = JSON.parse(kc.get(k) || "{}");
          if (prev && typeof prev === "object") payload = { ...prev, version: 1 };
        }
      } catch {}
      if (token) {
        const cookies = {};
        if (session && session.cookieMap instanceof Map) {
          for (const [ck, cv] of session.cookieMap.entries()) {
            if (ck && cv && cv !== "deleteMe") cookies[String(ck)] = String(cv);
          }
        }
        payload.authToken = token;
        payload.cookies = cookies;
        payload.extraHeaders = session && session.extraHeaders && typeof session.extraHeaders === "object" ? { ...session.extraHeaders } : {};
        payload.savedAtMs = nowMs;
      }
      if (semClean) {
        payload.semesterId = semClean;
        payload.semesterSavedAtMs = nowMs;
      }
      if (clearOc) {
        delete payload.openClass;
        delete payload.openClassSavedAtMs;
      } else if (oc) {
        payload.openClass = {
          settingId: String(oc.settingId || "").trim(),
          courseCode: String(oc.courseCode || "").trim(),
          courseName: String(oc.courseName || "").trim(),
          roomName: String(oc.roomName || "").trim(),
          roomNumber: String(oc.roomNumber || oc.roomIdRanges || "").trim(),
          arrangeDate: String(oc.arrangeDate || "").trim().slice(0, 10),
          startClassTime: String(oc.startClassTime || oc.startTime || "").trim().slice(0, 5),
          endClassTime: String(oc.endClassTime || oc.endTime || "").trim().slice(0, 5),
          attendanceStatus: String(oc.attendanceStatus != null ? oc.attendanceStatus : "0").trim() || "0",
          signInStatus: String(oc.signInStatus != null ? oc.signInStatus : "0").trim() || "0",
          studentCourseSign: String(oc.studentCourseSign || "").trim(),
          backGroundColor: String(oc.backGroundColor || "").trim(),
          studentOtherStatus: String(oc.studentOtherStatus || "").trim(),
          notEnrolled: Boolean(oc.notEnrolled),
          attendanceMethod: String(oc.attendanceMethod || "").trim(),
          attendanceStatusName: String(oc.attendanceStatusName || "").trim(),
        };
        payload.openClassSavedAtMs = nowMs;
      }
      kc.set(keyFor(u), JSON.stringify(payload));
      return true;
    } catch {
      return false;
    }
  };
  const clear = (username) => {
    const u = String(username || "").trim().toUpperCase();
    if (!u || !kc) return;
    try {
      const k = keyFor(u);
      if (kc.contains(k)) kc.remove(k);
    } catch {}
  };
  return { load, save, clear };
}

function isSessionExpiredError(err) {
  if (!err) return false;
  if (err.code === "ACAD_SESSION_EXPIRED") return true;
  const msg = String(err.message || err || "").toLowerCase();
  return /session expired|http\s*(301|302|401|403)|invalid data payload|unexpected token </.test(msg);
}

async function promptCredentials(existingUser = "", store = createKeychainAccountStore()) {
  let curUser = String(existingUser || "").trim().toUpperCase();
  let errNote = "";
  while (true) {
    const alert = new Alert();
    alert.title = existingUser ? `Update ${existingUser}` : "Sign in";
    alert.message = errNote
      ? `${errNote}\nLogin credentials · Saved locally in iOS Keychain.`
      : "Login credentials · Saved locally in iOS Keychain.";
    alert.addTextField("Student ID (e.g. CST2309001)", curUser);
    alert.addSecureTextField("Password", "");
    alert.addAction("Save & Check In");
    alert.addCancelAction("Cancel");
    const idx = await alert.presentAlert();
    if (idx === -1) return null;
    const u = (alert.textFieldValue(0) || "").trim().toUpperCase();
    const p = alert.textFieldValue(1) || "";
    if (!u || !p) {
      curUser = u || curUser;
      errNote = "Enter both Student ID and password.";
      continue;
    }
    return store.saveAccount(u, p);
  }
}

async function presentAccountManager({ allowCancel = true, store = createKeychainAccountStore() } = {}) {
  while (true) {
    const accounts = store.listAccounts();
    const active = store.activeUser();
    if (accounts.length === 0) {
      const created = await promptCredentials("", store);
      if (created) return { action: "switched", creds: created };
      return { action: allowCancel ? "signed_out" : "cancel", creds: null };
    }

    const sheet = new Alert();
    sheet.title = allowCancel ? "Accounts" : "Choose Account";
    sheet.message = allowCancel
      ? "Select an account to sign in, update a password, add another, or delete a saved account."
      : "Select an account to sign in.";

    for (const u of accounts) {
      sheet.addAction(u === active ? `✓ ${u}` : u);
    }
    const addIdx = accounts.length;
    sheet.addAction("+ Add Account");
    const updateIdx = accounts.length + 1;
    sheet.addAction("Update Password…");
    const delIdx = accounts.length + 2;
    sheet.addDestructiveAction("Delete Account…");
    sheet.addCancelAction(allowCancel ? "Back" : "Cancel");

    const choice = await sheet.presentSheet();
    if (choice === -1) {
      return { action: allowCancel ? "back" : "cancel", creds: null };
    }
    if (choice < accounts.length) {
      const picked = store.switchAccount(accounts[choice]);
      if (picked) return { action: "switched", creds: picked };
      continue;
    }
    if (choice === addIdx) {
      const created = await promptCredentials("", store);
      if (created) return { action: "switched", creds: created };
      continue;
    }
    if (choice === updateIdx) {
      let target = accounts[0];
      if (accounts.length > 1) {
        const pickUpd = new Alert();
        pickUpd.title = "Update Password";
        pickUpd.message = "Choose a saved account to update.";
        for (const u of accounts) pickUpd.addAction(u === active ? `✓ ${u}` : u);
        pickUpd.addCancelAction("Cancel");
        const uChoice = await pickUpd.presentSheet();
        if (uChoice === -1) continue;
        target = accounts[uChoice];
      }
      const updated = await promptCredentials(target, store);
      if (updated) return { action: "switched", creds: updated };
      continue;
    }
    if (choice === delIdx) {
      let target = accounts[0];
      if (accounts.length > 1) {
        const pickDel = new Alert();
        pickDel.title = "Delete Account";
        pickDel.message = "Choose a saved account to remove from this iPhone.";
        for (const u of accounts) pickDel.addDestructiveAction(u);
        pickDel.addCancelAction("Cancel");
        const dChoice = await pickDel.presentSheet();
        if (dChoice === -1) continue;
        target = accounts[dChoice];
      }
      const confirmDel = new Alert();
      confirmDel.title = `Delete ${target}?`;
      confirmDel.message = "Saved login credentials for this account will be removed from iOS Keychain.";
      confirmDel.addDestructiveAction("Delete");
      confirmDel.addCancelAction("Cancel");
      if ((await confirmDel.presentAlert()) === 0) {
        const remaining = store.removeAccount(target);
        if (remaining.length === 0) {
          allowCancel = false;
        } else if (target === active) {
          allowCancel = false;
        }
      }
    }
  }
}

async function ensureCredentials(forceReset = false, { interactive = true, store = createKeychainAccountStore() } = {}) {
  const accounts = store.listAccounts();
  if (forceReset) {
    if (!interactive) return null;
    return promptCredentials(store.activeUser(), store);
  }
  if (interactive && accounts.length > 1) {
    const picked = await presentAccountManager({ allowCancel: false, store });
    return picked && picked.action === "switched" ? picked.creds : null;
  }
  const active = store.loadActive();
  if (active) return active;
  if (!interactive) return null;
  return promptCredentials("", store);
}

async function loginCasScriptable(username, password) {
  const ticketReq = new Request(`${CAS_BASE}/v1/tickets`);
  ticketReq.method = "POST";
  ticketReq.timeoutInterval = 15;
  ticketReq.headers = {
    "Content-Type": "application/x-www-form-urlencoded",
    "X-Requested-With": "XMLHttpRequest",
    loginToken: "loginToken",
    "User-Agent": UA,
  };
  ticketReq.body = toFormBody({
    username: username.trim().toUpperCase(),
    password: encryptCasPassword(password),
    service: SHIRO_CAS_URL,
    loginType: "",
    id: "",
    code: "",
    otpcode: "",
  });

  const ticketData = await ticketReq.loadJSON();
  const errCode = String(
    (ticketData &&
      ((ticketData.data && ticketData.data.code) ||
        ticketData.code ||
        (ticketData.meta && ticketData.meta.code))) ||
      ""
  )
    .trim()
    .toUpperCase();
  if (["PASSERROR", "NOUSER", "USERLOCK", "USERDISABLED"].indexOf(errCode) >= 0) {
    const err = new Error("CAS login failed. Check your Student ID and password.");
    err.code = "ACAD_INVALID_LOGIN";
    throw err;
  }

  const ticket = (ticketData && ticketData.ticket) || (ticketData && ticketData.data && ticketData.data.ticket);
  if (!ticket) {
    throw new Error((ticketData && ticketData.meta && ticketData.meta.message) || errCode || "CAS did not return ticket");
  }

  const cookieMap = new Map();
  const shiroReq = new Request(`${SHIRO_CAS_URL}?ticket=${encodeURIComponent(ticket)}`);
  shiroReq.method = "GET";
  shiroReq.timeoutInterval = 15;
  shiroReq.headers = { "User-Agent": UA };
  shiroReq.onRedirect = () => null;
  await shiroReq.load();
  const shiroStatus = (shiroReq.response && shiroReq.response.statusCode) || 0;
  absorbResponseCookies(cookieMap, shiroReq);

  const infoReq = new Request(`${TRY_LOGIN_URL}?_t=${Math.floor(Date.now() / 1000)}`);
  infoReq.method = "POST";
  infoReq.timeoutInterval = 15;
  infoReq.body = "";
  const infoHeaders = {
    "User-Agent": UA,
    "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
    "X-Requested-With": "XMLHttpRequest",
    gatewayappid: "ly-cea-mlxyjwxt",
    gatewayserviceid: "ly-cea-mlxyjwxt",
  };
  const shiroCookieHeader = buildCookieHeader(cookieMap);
  if (shiroCookieHeader) {
    infoHeaders.Cookie = shiroCookieHeader;
  }
  infoReq.headers = infoHeaders;
  const infoData = await infoReq.loadJSON();
  const infoStatus = (infoReq.response && infoReq.response.statusCode) || 0;
  absorbResponseCookies(cookieMap, infoReq);

  const d = (infoData && infoData.data) || {};
  const authToken = cookieMap.get("Authorization") || d.authorization || d.tokenId || d.accessToken || "";
  if (!authToken) {
    throw new Error(
      `Academic Portal session initialization failed (shiro:${shiroStatus}, info:${infoStatus}, cookies:${cookieMap.size})`
    );
  }

  const extraHeaders = {};
  if (d.userId) extraHeaders.loginuserid = String(d.userId);
  if (d.userName && !/[^\x00-\xff]/.test(String(d.userName))) extraHeaders.loginusername = String(d.userName);
  if (d.departmentId) extraHeaders.loginuserdepid = String(d.departmentId);
  if (d.departmentName && !/[^\x00-\xff]/.test(String(d.departmentName))) extraHeaders.loginuserdepname = String(d.departmentName);
  if (d.orgId) extraHeaders.loginuserorgid = String(d.orgId);

  return { authToken, cookieMap, extraHeaders };
}

async function acadApi(session, apiPath, method = "POST", body = undefined) {
  const sep = apiPath.indexOf("?") >= 0 ? "&" : "?";
  const req = new Request(`${ACAD_BASE}${apiPath}${sep}_t=${Date.now()}`);
  req.method = method;
  req.timeoutInterval = 15;
  req.onRedirect = () => null;
  const headers = {
    "User-Agent": UA,
    Accept: "application/json, text/plain, */*",
    Origin: ACAD_BASE,
    Referer: `${ACAD_BASE}/mobile/`,
    gatewayappid: "ly-cea-mlxyjw-mobile",
    originflag: "1",
    "X-Requested-With": "XMLHttpRequest",
    Authorization: session.authToken,
    ...session.extraHeaders,
  };
  const cookieHeader = buildCookieHeader(session.cookieMap);
  if (cookieHeader) headers.Cookie = cookieHeader;
  if (body !== undefined) {
    headers["Content-Type"] = "application/json;charset=UTF-8";
    req.body = JSON.stringify(body);
  }
  req.headers = headers;
  const text = await req.loadString();
  absorbResponseCookies(session.cookieMap, req);
  const resp = req.response || {};
  const status = Number(resp.statusCode) || 0;
  const respHeaders = resp.headers || {};
  const locKey = Object.keys(respHeaders).find((k) => k.toLowerCase() === "location");
  const loc = locKey ? String(respHeaders[locKey] || "") : "";
  if (
    status === 301 ||
    status === 302 ||
    status === 401 ||
    status === 403 ||
    loc.toLowerCase().includes("cas.xmu.edu.my") ||
    String(resp.url || "").toLowerCase().includes("cas.xmu.edu.my")
  ) {
    const err = new Error(`Academic session expired (HTTP ${status || 401})`);
    err.code = "ACAD_SESSION_EXPIRED";
    throw err;
  }
  if (status >= 400) {
    throw new Error(`Academic API HTTP ${status} on ${apiPath}`);
  }
  try {
    return JSON.parse(text);
  } catch {
    if (/cas\.xmu\.edu\.my|<html/i.test(String(text || "").slice(0, 300))) {
      const err = new Error(`Academic session expired (non-JSON HTTP ${status || 200})`);
      err.code = "ACAD_SESSION_EXPIRED";
      throw err;
    }
    throw new Error(`Invalid JSON from ${apiPath}`);
  }
}

async function fetchSemesterId(session) {
  try {
    const res = await acadApi(session, "/mobile/api/jwxt-jcsj/common/semester/selectXnXqListTy", "GET");
    const d = res && res.data;
    if (typeof d === "string" && d.trim()) return d.trim();
    if (Array.isArray(d) && d.length > 0) {
      const todayISO = getMytParts().dateISO;
      const flagged = d.find((r) => String(r && r.sfdqxq) === "1" || (r && r.sfdqxq === true));
      if (flagged && (flagged.semester || flagged.semesterId)) return String(flagged.semester || flagged.semesterId).trim();
      const byDate = d.find((r) => {
        const start = String((r && r.ksrq) || "").slice(0, 10);
        const end = String((r && r.jsrq) || "").slice(0, 10);
        return start && end && start <= todayISO && todayISO <= end;
      });
      if (byDate && (byDate.semester || byDate.semesterId)) return String(byDate.semester || byDate.semesterId).trim();
    }
  } catch {}
  return inferSemesterId();
}

function offsetDateISO(dateISO, deltaDays) {
  const parts = String(dateISO || "").split("-").map(Number);
  if (parts.length !== 3 || parts.some((n) => !Number.isFinite(n))) return dateISO;
  const d = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2] + deltaDays));
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`;
}

function classifyClassBadge(cls, dayOffset = 0, nowParts = null) {
  const parts = nowParts || getMytParts();
  const signed = isSignedIn(cls);
  const open = dayOffset === 0 && isOpenForStudent(cls, parts);
  const codeSt = getStatusCode(cls);
  const closedAtt = isAttendanceClosed(cls);
  const timeEnded = isClassTimeEnded(cls, parts);
  const hasRecordedSlot = Boolean(cls && cls.settingId) && (
    codeSt !== "" ||
    (String((cls && cls.backGroundColor) || "").trim() === "" &&
      String((cls && cls.studentCourseSign) || "").trim() === "" &&
      String((cls && cls.attendanceStatusName) || "").trim() === "")
  );

  if (signed) return { label: "Signed In", tone: "accent" };
  if (open) return { label: "Open", tone: "warn" };
  if (isOnLeave(cls)) return { label: "On Leave", tone: "info" };
  if (isNotApplicable(cls)) return { label: "N/A", tone: "muted" };
  if (isTruthyFlag(cls && cls.teacherMarkedAbsentLocked)) return { label: "Absent", tone: "danger" };
  if (dayOffset > 0) return { label: "Upcoming", tone: "info" };
  if (dayOffset < 0) return hasRecordedSlot ? { label: "Absent", tone: "danger" } : { label: "Past", tone: "muted" };
  if (closedAtt && !timeEnded) return hasRecordedSlot ? { label: "Closed", tone: "danger" } : { label: "Closed", tone: "muted" };
  if (timeEnded || closedAtt) return hasRecordedSlot ? { label: "Absent", tone: "danger" } : { label: "Ended", tone: "muted" };
  return { label: "Not Open", tone: "muted" };
}

function summarizeTodayStatus(classes, nowParts = null) {
  const rows = Array.isArray(classes) ? classes : [];
  const parts = nowParts || getMytParts();
  const openCls = rows.filter((c) => isOpenForStudent(c, parts));
  if (openCls.length > 0) return `${openCls.length} open`;
  if (rows.length === 0) return "No open attendance";
  const relevant = rows.filter((c) => !isNotApplicable(c) && !isOnLeave(c));
  if (relevant.length > 0 && relevant.every((c) => isSignedIn(c))) return "All signed in";

  const nowM = toMinutes(parts.timeHHMM);
  const isOngoing = (c) => {
    if (isClassTimeEnded(c, parts)) return false;
    const bg = String((c && c.backGroundColor) || "").trim();
    if (bg === "1") return true;
    if (bg === "0") return false;
    const sM = toMinutes(c && (c.startClassTime || c.startTime));
    const eM = toMinutes(c && (c.endClassTime || c.endTime));
    return nowM >= 0 && sM >= 0 && eM >= 0 && sM <= nowM && nowM <= eM;
  };

  if (
    relevant.some(
      (c) =>
        !isSignedIn(c) &&
        (isAttendanceClosed(c) || isTruthyFlag(c && c.teacherMarkedAbsentLocked)) &&
        isOngoing(c)
    )
  ) {
    return "Attendance closed";
  }

  if (
    relevant.length > 0 &&
    relevant.every((c) => isSignedIn(c) || isClassEnded(c, parts) || isTruthyFlag(c && c.teacherMarkedAbsentLocked))
  ) {
    const anyMissed = relevant.some(
      (c) => !isSignedIn(c) && (Boolean(c && c.settingId) || isAttendanceClosed(c) || isTruthyFlag(c && c.teacherMarkedAbsentLocked))
    );
    return anyMissed ? "Attendance ended" : "All classes ended";
  }

  if (relevant.some((c) => !isSignedIn(c) && isOngoing(c))) {
    return "Attendance not open yet";
  }
  return "No open attendance";
}

function assertAcadMetaOk(json, label, { allowListData = false } = {}) {
  const meta = json && json.meta && typeof json.meta === "object" ? json.meta : {};
  if (meta.success === false) {
    throw new Error(meta.message || `${label} returned success=false`);
  }
  const sc = meta.statusCode != null ? String(meta.statusCode).trim() : "";
  if (sc && sc !== "200") {
    throw new Error(meta.message || `${label} statusCode ${sc}`);
  }
  const d = json && json.data;
  if (allowListData) {
    if (!d || typeof d !== "object") {
      throw new Error(`Network error: invalid data payload on ${label}`);
    }
    const records = Array.isArray(d) ? d : (d.records || d.list || []);
    if (!Array.isArray(records)) {
      throw new Error(`Network error: non-list records on ${label}`);
    }
    return records;
  }
  if (!d || typeof d !== "object" || Array.isArray(d)) {
    throw new Error(`Network error: invalid data payload on ${label}`);
  }
  const records = d.records || d.list || d.rows || [];
  if (!Array.isArray(records)) {
    throw new Error(`Network error: non-list records on ${label}`);
  }
  return records;
}

async function fetchClassesForDate(session, semesterId, dateISO) {
  const targetISO = dateISO || getMytParts().dateISO;
  const json = await acadApi(session, "/mobile/api/jwxt-ktkq/mobile/attendanceStudent/query/opt", "POST", {
    pageNo: 1,
    pageSize: 1000,
    param: { menuType: "4", arrangeDate: targetISO, semesterId },
  });
  return assertAcadMetaOk(json, "attendance query/opt");
}

async function fetchTodayClasses(session, semesterId) {
  return fetchClassesForDate(session, semesterId, getMytParts().dateISO);
}

const MY_SELANGOR_HOLIDAYS = {
  "2025-01-01": "New Year's Day",
  "2025-01-29": "Chinese New Year",
  "2025-01-30": "Chinese New Year",
  "2025-02-11": "Thaipusam",
  "2025-03-18": "Nuzul Al-Quran",
  "2025-03-31": "Hari Raya Aidilfitri",
  "2025-04-01": "Hari Raya Aidilfitri",
  "2025-05-01": "Labour Day",
  "2025-05-12": "Wesak Day",
  "2025-06-02": "Agong's Birthday",
  "2025-06-07": "Hari Raya Haji",
  "2025-06-27": "Awal Muharram",
  "2025-08-31": "National Day",
  "2025-09-01": "National Day (Observed)",
  "2025-09-05": "Maulidur Rasul",
  "2025-09-16": "Malaysia Day",
  "2025-10-20": "Deepavali",
  "2025-12-11": "Sultan of Selangor's Birthday",
  "2025-12-25": "Christmas Day",
  "2026-01-01": "New Year's Day",
  "2026-02-01": "Thaipusam",
  "2026-02-02": "Thaipusam (Observed)",
  "2026-02-17": "Chinese New Year",
  "2026-02-18": "Chinese New Year",
  "2026-03-07": "Nuzul Al-Quran",
  "2026-03-20": "Hari Raya Aidilfitri",
  "2026-03-21": "Hari Raya Aidilfitri",
  "2026-05-01": "Labour Day",
  "2026-05-27": "Hari Raya Haji",
  "2026-05-31": "Wesak Day",
  "2026-06-01": "Agong's Birthday",
  "2026-06-17": "Awal Muharram",
  "2026-08-25": "Maulidur Rasul",
  "2026-08-31": "National Day",
  "2026-09-16": "Malaysia Day",
  "2026-11-08": "Deepavali",
  "2026-11-09": "Deepavali (Observed)",
  "2026-12-11": "Sultan of Selangor's Birthday",
  "2026-12-25": "Christmas Day",
  "2027-01-01": "New Year's Day",
  "2027-01-22": "Thaipusam",
  "2027-02-06": "Chinese New Year",
  "2027-02-07": "Chinese New Year",
  "2027-02-08": "Chinese New Year (Observed)",
  "2027-02-24": "Nuzul Al-Quran",
  "2027-03-10": "Hari Raya Aidilfitri",
  "2027-03-11": "Hari Raya Aidilfitri",
  "2027-05-01": "Labour Day",
  "2027-05-17": "Hari Raya Haji",
  "2027-05-20": "Wesak Day",
  "2027-06-06": "Awal Muharram",
  "2027-06-07": "Agong's Birthday",
  "2027-08-15": "Maulidur Rasul",
  "2027-08-31": "National Day",
  "2027-09-16": "Malaysia Day",
  "2027-10-28": "Deepavali",
  "2027-12-11": "Sultan of Selangor's Birthday",
  "2027-12-25": "Christmas Day",
};

const CAL_DAY_COLS = [
  ["sunday", "sunFestivalName", "sunRemark"],
  ["monday", "monFestivalName", "monRemark"],
  ["tuesday", "tuesFestivalName", "tuesRemark"],
  ["wednesday", "wednesFestivalName", "wednesRemark"],
  ["thursday", "thursFestivalName", "thursRemark"],
  ["friday", "friFestivalName", "friRemark"],
  ["saturday", "saturFestivalName", "saturRemark"],
];

function parseAcademicCalendar(records, { semesterId = "", todayISO = "" } = {}) {
  const refToday = String(todayISO || getMytParts().dateISO).slice(0, 10);
  const weeksByDate = {};
  const holidaysByDate = { ...MY_SELANGOR_HOLIDAYS };
  let currentWeek = null;
  let totalWeeks = 0;

  for (const row of Array.isArray(records) ? records : []) {
    if (!row || typeof row !== "object") continue;
    const ym = String(row.yearMonth || "").trim().slice(0, 7);
    const wk = row.week != null && row.week !== "" && Number.isFinite(Number(row.week)) ? Number(row.week) : null;
    if (wk != null && wk > totalWeeks) totalWeeks = wk;
    if (wk != null && String(row.isCurrentWeek || "").trim() === "1") currentWeek = wk;
    if (ym.length !== 7 || ym[4] !== "-") continue;
    for (const [dayCol, festCol, remCol] of CAL_DAY_COLS) {
      const rawDay = String(row[dayCol] || "").trim();
      if (!/^\d+$/.test(rawDay)) continue;
      const iso = `${ym}-${String(Number(rawDay)).padStart(2, "0")}`;
      if (wk != null) weeksByDate[iso] = wk;
      const label = String(row[festCol] || "").trim() || String(row[remCol] || "").trim();
      if (label) holidaysByDate[iso] = label;
    }
  }
  if (currentWeek == null && weeksByDate[refToday] != null) currentWeek = weeksByDate[refToday];
  return { semesterId, totalWeeks, currentWeek, weeksByDate, holidaysByDate };
}

function getDateCalendarInfo(dateISO, calendar = null, classes = null) {
  const clean = String(dateISO || "").trim().slice(0, 10);
  let week = calendar && calendar.weeksByDate && calendar.weeksByDate[clean] != null ? calendar.weeksByDate[clean] : null;
  if (week == null && Array.isArray(classes)) {
    for (const c of classes) {
      const w = String((c && c.week) || "").trim();
      if (/^\d+$/.test(w)) {
        week = Number(w);
        break;
      }
    }
  }
  const holidays = (calendar && calendar.holidaysByDate) || MY_SELANGOR_HOLIDAYS;
  const holiday = String(holidays[clean] || "").trim();
  return { week, weekLabel: week != null ? `W${week}` : "", holiday };
}

async function fetchAcademicCalendar(session, semesterId) {
  try {
    const q = encodeURIComponent(String(semesterId || ""));
    const json = await acadApi(session, `/mobile/api/jwxt-jcsj/calendar/query?yearSemesterId=${q}&pageNo=1&pageSize=100`, "GET");
    const d = json && json.data;
    const records = Array.isArray(d) ? d : (d && (d.records || d.list)) || [];
    return parseAcademicCalendar(records, { semesterId });
  } catch {
    return parseAcademicCalendar([], { semesterId });
  }
}

async function fetchSemesterClasses(session, semesterId) {
  const json = await acadApi(session, "/mobile/api/jwxt-ktkq/mobile/attendanceStudent/query/opt", "POST", {
    pageNo: 1,
    pageSize: 1000,
    param: { menuType: "4", semesterId },
  });
  return assertAcadMetaOk(json, "semester query/opt");
}

async function fetchCourseAttendanceRecords(session, semesterId) {
  const json = await acadApi(session, "/mobile/api/jwxt-ktkq/mobile/attendance/queryStudentCourse", "POST", {
    pageNo: 1,
    pageSize: 500,
    param: { termId: semesterId },
  });
  const records = assertAcadMetaOk(json, "queryStudentCourse", { allowListData: true });
  return records.filter((r) => {
    if (!r || typeof r !== "object") return false;
    const term = String(r.termId || r.semesterId || "").trim();
    return !semesterId || !term || term === semesterId;
  });
}

function fmtHoursShort(v) {
  const r = Math.round(Number(v || 0) * 10) / 10;
  return Math.abs(r - Math.round(r)) < 0.05 ? `${Math.round(r)}h` : `${r.toFixed(1)}h`;
}

function pickSkippableSessions(durations, budget, desc) {
  if (!Array.isArray(durations) || durations.length === 0 || budget <= 1e-6) return [];
  const sorted = durations.slice().sort((a, b) => (desc ? b - a : a - b));
  let used = 0;
  const picked = [];
  for (const d of sorted) {
    if (d <= 0) continue;
    if (used + d <= budget + 1e-6) {
      used += d;
      picked.push(d);
    } else {
      break;
    }
  }
  return picked;
}

function countSkippableSessions(durations, budget, desc) {
  return pickSkippableSessions(durations, budget, desc).length;
}

function formatDurationCombo(picked) {
  if (!picked || picked.length === 0) return "";
  const counts = new Map();
  for (const d of picked) {
    const lbl = fmtHoursShort(d);
    counts.set(lbl, (counts.get(lbl) || 0) + 1);
  }
  return Array.from(counts.entries())
    .map(([lbl, cnt]) => `${cnt}×${lbl}`)
    .join("+");
}

function formatSkipBreakdown(remDurs, safeSkipH, safeMin, safeMax) {
  if (safeMax <= 0 || safeMin === safeMax) return "";
  const shortCombo = formatDurationCombo(pickSkippableSessions(remDurs, safeSkipH, false));
  if (!shortCombo) return "";
  if (safeMin === 0) return `${shortCombo} only`;
  const longCombo = formatDurationCombo(pickSkippableSessions(remDurs, safeSkipH, true));
  if (!longCombo || longCombo === shortCombo) return shortCombo;
  return `${longCombo} or ${shortCombo}`;
}

function computeAttendanceSummary(
  courseRecords,
  semesterClasses,
  { semesterId = "", todayISO = "", nowHHMM = "", nowDateISO = "", nowHHmm = "", threshold = 0.8 } = {}
) {
  const nowParts = getMytParts();
  const refDate = String(todayISO || nowDateISO || nowParts.dateISO).slice(0, 10);
  const refHHMM = String(nowHHMM || nowHHmm || nowParts.timeHHMM);
  const remById = {};
  const remByCode = {};
  const fallback = {};

  for (const cls of Array.isArray(semesterClasses) ? semesterClasses : []) {
    if (!cls || typeof cls !== "object") continue;
    const cid = String(cls.courseId || "").trim();
    const code = String(cls.courseCode || "").trim();
    const name = String(cls.courseName || cls.openGroupName || "").trim();
    const sM = toMinutes(cls.startClassTime || cls.startTime || "");
    const eM = toMinutes(cls.endClassTime || cls.endTime || "");
    const dur = sM >= 0 && eM > sM ? Math.round(((eM - sM) / 60) * 100) / 100 : 2.0;
    const st = getStatusCode(cls);
    const ended = isClassEnded(cls, { dateISO: refDate, timeHHMM: refHHMM });
    const arrDate = String(cls.arrangeDate || "").trim().slice(0, 10);
    const isFuture =
      st !== "0" &&
      st !== "1" &&
      st !== "2" &&
      !isNotApplicable(cls) &&
      !isOnLeave(cls) &&
      String(cls.studentCourseSign || "").trim() !== "2" &&
      !ended &&
      (!arrDate || arrDate >= refDate);
    if (isFuture) {
      if (cid) (remById[cid] = remById[cid] || []).push(dur);
      if (code) (remByCode[code] = remByCode[code] || []).push(dur);
    }
    const key = code || cid;
    if (key) {
      if (!fallback[key]) {
        fallback[key] = {
          courseId: cid,
          courseCode: code,
          courseName: name,
          attendedCount: 0,
          absentCount: 0,
          attendedLearningTime: 0,
          absenceHours: 0,
          actualLearningTime: 0,
          leaveLearningTime: 0,
          attendanceRatePercent: null,
          noPhysicalClass: false,
        };
      }
      if (name && !fallback[key].courseName) fallback[key].courseName = name;
      if (st === "1") {
        fallback[key].attendedCount += 1;
        fallback[key].attendedLearningTime += dur;
        fallback[key].actualLearningTime += dur;
      } else if (st === "0" && cls.settingId && ended) {
        fallback[key].absentCount += 1;
        fallback[key].absenceHours += dur;
        fallback[key].actualLearningTime += dur;
      }
    }
  }

  const src = Array.isArray(courseRecords) && courseRecords.length > 0 ? courseRecords : Object.values(fallback);
  const courses = [];
  for (const raw of src) {
    const cid = String(raw.courseId || "").trim();
    const code = String(raw.courseCode || "").trim();
    const name = String(raw.courseName || raw.courseEnglishName || "").trim();
    if (!code && !name) continue;
    const noPhys = Boolean(raw.noPhysicalClass);
    const attendedCount = Number(raw.attendedCount) || 0;
    const absentCount = Number(raw.absentCount) || 0;
    const attendedH = Number(raw.attendedLearningTime) || 0;
    const absentH = Number(raw.absenceHours) || 0;
    const leaveH = Number(raw.leaveLearningTime) || 0;
    let conductedH = Number(raw.actualLearningTime) || 0;
    if (conductedH <= 0 && (attendedH > 0 || absentH > 0)) conductedH = attendedH + absentH + leaveH;

    const remDurs = remById[cid] || remByCode[code] || [];
    const remCount = remDurs.length;
    const remH = Math.round(remDurs.reduce((a, b) => a + b, 0) * 100) / 100;
    const projTotalH = Math.round((conductedH + remH) * 100) / 100;

    let ratePct = null;
    if (raw.attendanceRatePercent != null && raw.attendanceRatePercent !== "" && Number.isFinite(Number(raw.attendanceRatePercent))) {
      ratePct = Math.round(Number(raw.attendanceRatePercent));
    } else if (conductedH > 0) {
      ratePct = Math.round((100 * Math.max(0, conductedH - absentH)) / conductedH);
    }

    const maxAbsentH = projTotalH * (1 - threshold);
    const safeSkipH = projTotalH > 0 ? Math.round(Math.min(remH, Math.max(0, maxAbsentH - absentH)) * 100) / 100 : 0;
    const safeMin = countSkippableSessions(remDurs, safeSkipH, true);
    const safeMax = countSkippableSessions(remDurs, safeSkipH, false);
    const bestFinal =
      projTotalH > 0 ? Math.round(((100 * Math.max(0, projTotalH - absentH)) / projTotalH) * 10) / 10 : 100;

    let skipLabel = "N/A";
    let skipTone = "neutral";
    let rateTone = "neutral";
    if (noPhys || (conductedH <= 0 && remCount === 0)) {
      skipLabel = "N/A";
    } else if (bestFinal + 1e-6 < threshold * 100) {
      skipLabel = "Below 80%";
      skipTone = "danger";
      rateTone = "danger";
    } else if (remCount === 0) {
      const ok = ratePct == null || ratePct >= Math.round(threshold * 100);
      skipLabel = ok ? "Final" : "Below 80%";
      skipTone = ok ? "success" : "danger";
      rateTone = ok ? "success" : "danger";
    } else if (safeMax === 0) {
      skipLabel = "0 skips left";
      skipTone = "danger";
      rateTone = ratePct != null && ratePct < 80 ? "danger" : "warn";
    } else if (safeMin === 0) {
      skipLabel = `${fmtHoursShort(safeSkipH)} left`;
      skipTone = "warn";
      rateTone = ratePct != null && ratePct < 85 ? "warn" : "success";
    } else if (safeMin === 1) {
      skipLabel = safeMax === 1 ? "1 skip left" : `1–${safeMax} skips`;
      skipTone = "warn";
      rateTone = ratePct != null && ratePct < 85 ? "warn" : "success";
    } else {
      skipLabel = safeMin === safeMax ? `${safeMin} skips left` : `${safeMin}–${safeMax} skips`;
      skipTone = "success";
      rateTone = ratePct == null || ratePct >= 85 ? "success" : "warn";
    }

    const skipBreakdown = remCount > 0 ? formatSkipBreakdown(remDurs, safeSkipH, safeMin, safeMax) : "";
    const metaParts = [];
    if (conductedH > 0) metaParts.push(`${fmtHoursShort(attendedH)}/${fmtHoursShort(conductedH)}`);
    if (absentCount > 0) metaParts.push(`${absentCount} absent`);
    else if (conductedH > 0) metaParts.push("0 absent");
    if (remCount > 0) metaParts.push(`${remCount} left`);
    if (remCount > 0 && safeSkipH > 0) {
      const buf = `${fmtHoursShort(safeSkipH)} buffer`;
      metaParts.push(skipBreakdown ? `${buf} (${skipBreakdown})` : buf);
    }

    courses.push({
      courseId: cid,
      courseCode: code,
      courseName: name,
      title: `${code} ${name}`.trim() || "Course",
      ratePercent: ratePct,
      rateLabel: ratePct != null ? `${ratePct}%` : "N/A",
      rateTone,
      attendedCount,
      absentCount,
      safeSkipHours: safeSkipH,
      safeSkipMin: safeMin,
      safeSkipMax: safeMax,
      skipBreakdown,
      skipLabel,
      skipTone,
      meta: metaParts.join(" · ") || "No records yet",
      noPhysicalClass: noPhys,
    });
  }

  courses.sort((a, b) => {
    const aNa = a.noPhysicalClass || a.ratePercent == null ? 1 : 0;
    const bNa = b.noPhysicalClass || b.ratePercent == null ? 1 : 0;
    if (aNa !== bNa) return aNa - bNa;
    if (a.safeSkipMin !== b.safeSkipMin) return a.safeSkipMin - b.safeSkipMin;
    if (a.safeSkipHours !== b.safeSkipHours) return a.safeSkipHours - b.safeSkipHours;
    const aR = a.ratePercent == null ? 999 : a.ratePercent;
    const bR = b.ratePercent == null ? 999 : b.ratePercent;
    if (aR !== bR) return aR - bR;
    return a.courseCode.localeCompare(b.courseCode);
  });

  const rated = courses.filter((c) => !c.noPhysicalClass && c.ratePercent != null).map((c) => c.ratePercent);
  const overallRatePercent = rated.length ? Math.round(rated.reduce((a, b) => a + b, 0) / rated.length) : null;
  return {
    semesterId,
    thresholdPercent: Math.round(threshold * 100),
    overallRatePercent,
    courses,
  };
}

async function fetchAttendanceSummaryScriptable(session, semesterId) {
  const [courseRecs, semClasses] = await Promise.all([
    fetchCourseAttendanceRecords(session, semesterId).catch(() => []),
    fetchSemesterClasses(session, semesterId),
  ]);
  const summary = computeAttendanceSummary(courseRecs, semClasses, { semesterId });
  summary.semesterClasses = semClasses;
  return summary;
}

function sfSymbolImage(name, size = 22) {
  if (typeof SFSymbol === "undefined" || !SFSymbol.named) return null;
  try {
    const sym = SFSymbol.named(name);
    if (!sym) return null;
    sym.applyFont(Font.systemFont(size));
    return sym.image;
  } catch {
    return null;
  }
}

function formatCompactDateIos(dateISO) {
  const parts = String(dateISO || "").split("-").map(Number);
  if (parts.length !== 3 || parts.some((n) => !Number.isFinite(n))) return String(dateISO || "");
  const d = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2]));
  const days = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  return `${days[d.getUTCDay()]}, ${d.getUTCDate()} ${months[d.getUTCMonth()]}`;
}

function drawStatusBadgeImage(kind) {
  if (typeof DrawContext === "undefined" || typeof Path === "undefined") {
    return sfSymbolImage(
      kind === "ok" ? "checkmark.circle.fill" : kind === "err" ? "exclamationmark.triangle.fill" : "calendar.circle.fill",
      26
    );
  }
  try {
    const isDark = typeof Device !== "undefined" && Device.isUsingDarkAppearance && Device.isUsingDarkAppearance();
    const ctx = new DrawContext();
    ctx.size = new Size(38, 38);
    ctx.opaque = false;
    ctx.respectScreenScale = true;
    const bgHex =
      kind === "ok"
        ? isDark ? "#153D29" : "#FFFFFF"
        : kind === "err"
        ? isDark ? "#4A1C20" : "#FFFFFF"
        : isDark ? "#173257" : "#EAF3FF";
    const fgHex =
      kind === "ok"
        ? isDark ? "#34D399" : "#0F5C3A"
        : kind === "err"
        ? isDark ? "#F87171" : "#B91C1C"
        : isDark ? "#60A5FA" : "#0057B8";
    ctx.setFillColor(new Color(bgHex));
    ctx.fillEllipse(new Rect(1, 1, 36, 36));
    ctx.setStrokeColor(new Color(fgHex));
    ctx.setLineWidth(2.6);
    if (kind === "ok") {
      const p = new Path();
      p.move(new Point(11.5, 19.8));
      p.addLine(new Point(16.6, 24.8));
      p.addLine(new Point(27.0, 13.8));
      ctx.addPath(p);
      ctx.strokePath();
    } else if (kind === "err") {
      const p = new Path();
      p.move(new Point(19, 11.5));
      p.addLine(new Point(19, 21.2));
      ctx.addPath(p);
      ctx.strokePath();
      ctx.setFillColor(new Color(fgHex));
      ctx.fillEllipse(new Rect(17.3, 24.6, 3.4, 3.4));
    } else {
      ctx.setLineWidth(2.1);
      const box = new Path();
      box.addRoundedRect(new Rect(10.5, 12.5, 17, 15), 3.5, 3.5);
      ctx.addPath(box);
      ctx.strokePath();
      const bar = new Path();
      bar.move(new Point(10.5, 17.5));
      bar.addLine(new Point(27.5, 17.5));
      bar.move(new Point(15, 10.2));
      bar.addLine(new Point(15, 14.0));
      bar.move(new Point(23, 10.2));
      bar.addLine(new Point(23, 14.0));
      ctx.addPath(bar);
      ctx.strokePath();
    }
    return ctx.getImage();
  } catch {
    return sfSymbolImage(
      kind === "ok" ? "checkmark.circle.fill" : kind === "err" ? "exclamationmark.triangle.fill" : "calendar.circle.fill",
      26
    );
  }
}

function drawStatsBarImage(ratePercent, tone, threshold = 80) {
  if (typeof DrawContext === "undefined" || typeof Path === "undefined") return null;
  try {
    const isDark = typeof Device !== "undefined" && Device.isUsingDarkAppearance && Device.isUsingDarkAppearance();
    const w = 116;
    const h = 12;
    const ctx = new DrawContext();
    ctx.size = new Size(w, h);
    ctx.opaque = false;
    ctx.respectScreenScale = true;
    const trackPath = new Path();
    trackPath.addRoundedRect(new Rect(0, 3.5, w, 5), 2.5, 2.5);
    ctx.setFillColor(new Color(isDark ? "#2C2C2E" : "#ECECF0"));
    ctx.addPath(trackPath);
    ctx.fillPath();

    const pct = Math.max(0, Math.min(100, Number(ratePercent) || 0));
    const fillW = Math.max(pct > 0 ? 5 : 0, (w * pct) / 100);
    if (fillW > 0) {
      const fillHex =
        tone === "danger"
          ? isDark ? "#F87171" : "#DC2626"
          : tone === "warn"
          ? isDark ? "#F59E0B" : "#D97706"
          : tone === "success"
          ? isDark ? "#34D399" : "#0F5C3A"
          : isDark ? "#8E8E93" : "#8E8E93";
      const fillPath = new Path();
      fillPath.addRoundedRect(new Rect(0, 3.5, fillW, 5), 2.5, 2.5);
      ctx.setFillColor(new Color(fillHex));
      ctx.addPath(fillPath);
      ctx.fillPath();
    }

    const markX = Math.max(2, Math.min(w - 3, (w * threshold) / 100 - 1));
    ctx.setFillColor(new Color(isDark ? "#F5F5F7" : "#1D1D1F", isDark ? 0.55 : 0.38));
    ctx.fillRect(new Rect(markX, 1, 2, 10));
    return ctx.getImage();
  } catch {
    return null;
  }
}

async function presentIosSheet(
  title,
  body,
  {
    classes = null,
    offerWifiSettings = false,
    onSwitchAccount = null,
    wifiSsid = "",
    username = "",
    loadDay = null,
    loadStats = null,
    calendar = null,
    hideHomeIcon = false,
    onHomeIconTapped = null,
  } = {}
) {
  if (typeof UITable === "undefined" || !Array.isArray(classes)) return false;
  const table = new UITable();
  table.showSeparators = true;

  const cleanTitle = String(title || "XMUM Attendance").replace(/\s*[✅❌⚠️]\s*/g, "").trim();
  const hasOk = /✅/.test(String(title || ""));
  const isErr = /❌/.test(String(title || "")) || (!hasOk && /fail|error|not on/i.test(String(body || "")));
  const isOk = !isErr && (hasOk || /signed in/i.test(String(body || "")));
  const dyn = (lightHex, darkHex) =>
    typeof Color !== "undefined" && Color.dynamic
      ? Color.dynamic(new Color(lightHex), new Color(darkHex))
      : new Color(lightHex);

  const accent = dyn("#0F5C3A", "#34D399");
  const ink = dyn("#1D1D1F", "#F5F5F7");
  const muted = dyn("#5A5A5F", "#A1A1A6");
  const warn = dyn("#945200", "#FBBF24");
  const danger = dyn("#B91C1C", "#F87171");
  const info = dyn("#0057B8", "#60A5FA");
  const okTintBg = dyn("#E8F5EE", "#0F291C");
  const errTintBg = dyn("#FDECEC", "#2D1215");
  const segBg = dyn("#F5F5F7", "#1C1C1E");

  const dayCache = { today: classes };
  const dayErrors = {};
  const dayLoading = {};
  let activeDay = "today";
  let statsCache = null;
  let statsLoading = false;
  let statsError = "";
  let sheetPresented = false;
  let requestedAccountAction = false;

  const toneColor = (t) => (t === "success" ? accent : t === "warn" ? warn : t === "danger" ? danger : t === "info" ? info : muted);

  const fetchStatsNow = async () => {
    if (statsLoading || typeof loadStats !== "function") return;
    statsLoading = true;
    statsError = "";
    if (sheetPresented && activeDay === "stats") {
      rebuild();
      table.reload();
    }
    try {
      const todayISO = getMytParts().dateISO;
      const res = await loadStats();
      statsCache = res;
      if (statsCache && Array.isArray(statsCache.semesterClasses) && statsCache.semesterClasses.length > 0) {
        const yISO = offsetDateISO(todayISO, -1);
        const tISO = offsetDateISO(todayISO, 1);
        if (!dayCache.yesterday) {
          dayCache.yesterday = statsCache.semesterClasses
            .filter((c) => String((c && c.arrangeDate) || "").slice(0, 10) === yISO)
            .sort((a, b) => String(a.startClassTime || "").localeCompare(String(b.startClassTime || "")));
          dayErrors.yesterday = "";
        }
        if (!dayCache.tomorrow) {
          dayCache.tomorrow = statsCache.semesterClasses
            .filter((c) => String((c && c.arrangeDate) || "").slice(0, 10) === tISO)
            .sort((a, b) => String(a.startClassTime || "").localeCompare(String(b.startClassTime || "")));
          dayErrors.tomorrow = "";
        }
      }
    } catch (e) {
      statsError = String((e && e.message) || "Could not load rates.");
    }
    statsLoading = false;
    if (sheetPresented && activeDay === "stats") {
      rebuild();
      table.reload();
    }
  };

  const fetchDayNow = async (key) => {
    if (dayLoading[key] || typeof loadDay !== "function") return;
    dayLoading[key] = true;
    dayErrors[key] = "";
    if (sheetPresented && activeDay === key) {
      rebuild();
      table.reload();
    }
    try {
      dayCache[key] = await loadDay(key);
    } catch (e) {
      dayErrors[key] = String((e && e.message) || "Could not load schedule.");
    }
    dayLoading[key] = false;
    if (sheetPresented && activeDay === key) {
      rebuild();
      table.reload();
    }
  };

  const rebuild = () => {
    table.removeAllRows();

    const todayISO = getMytParts().dateISO;
    const todayCal = getDateCalendarInfo(todayISO, calendar, classes);

    // Unified Apple Header Row with Dark-Mode-aware DrawContext badge + dynamic height
    const metaParts = [];
    if (wifiSsid) metaParts.push(`● ${wifiSsid}`);
    if (todayCal.weekLabel) metaParts.push(todayCal.weekLabel);
    if (username) metaParts.push(username);
    metaParts.push(`v${SCRIPT_VERSION}`);
    const subLine = body ? `${body}\n${metaParts.join(" · ")}` : metaParts.join(" · ");
    const estSubLines = subLine
      .split("\n")
      .reduce((acc, ln) => acc + Math.max(1, Math.ceil(ln.length / 40)), 0);

    const headerRow = new UITableRow();
    headerRow.isHeader = true;
    headerRow.height = Math.max(76, Math.min(138, 46 + estSubLines * 17));
    if (isOk) headerRow.backgroundColor = okTintBg;
    else if (isErr) headerRow.backgroundColor = errTintBg;

    const badgeImg = drawStatusBadgeImage(isOk ? "ok" : isErr ? "err" : "info");
    if (badgeImg) {
      const iconCell = headerRow.addImage(badgeImg);
      iconCell.widthWeight = 16;
    }
    const headText = headerRow.addText(cleanTitle, subLine);
    headText.widthWeight = 84;
    headText.titleFont = Font.boldSystemFont(18);
    headText.subtitleFont = Font.systemFont(12);
    headText.titleColor = isOk ? accent : isErr ? danger : ink;
    headText.subtitleColor = muted;
    table.addRow(headerRow);

    // Apple Day + Stats Switcher Row (compact labels prevent 375pt truncation)
    if (typeof loadDay === "function" || typeof loadStats === "function") {
      const tabRow = new UITableRow();
      tabRow.height = 46;
      tabRow.backgroundColor = segBg;
      const hasStats = typeof loadStats === "function";
      const days = hasStats
        ? [
            ["yesterday", "Yest.", 25],
            ["today", "Today", 25],
            ["tomorrow", "Tmrw", 25],
            ["stats", "Stats", 25],
          ]
        : [
            ["yesterday", "Yesterday", 34],
            ["today", "Today", 32],
            ["tomorrow", "Tomorrow", 34],
          ];
      for (const [key, label, weight] of days) {
        const isSel = activeDay === key;
        const btn = tabRow.addButton(isSel ? `● ${label}` : label);
        btn.centerAligned();
        btn.widthWeight = weight;
        btn.onTap = async () => {
          if (activeDay === key) return;
          activeDay = key;
          if (key === "stats") {
            if (!statsCache && !statsLoading && typeof loadStats === "function") {
              await fetchStatsNow();
              return;
            }
          } else if (!dayCache[key] && !dayLoading[key] && typeof loadDay === "function") {
            await fetchDayNow(key);
            return;
          }
          rebuild();
          table.reload();
        };
      }
      table.addRow(tabRow);
    }

    if (activeDay === "stats") {
      if (statsLoading) {
        const loadRow = new UITableRow();
        loadRow.height = 60;
        const lc = loadRow.addText("Loading attendance rates…");
        lc.centerAligned();
        lc.titleFont = Font.systemFont(14);
        lc.titleColor = muted;
        table.addRow(loadRow);
      } else if (statsError) {
        const errRow = new UITableRow();
        errRow.height = 68;
        const ec = errRow.addText("Could not load stats", `${statsError} · Tap to retry`);
        ec.titleFont = Font.semiboldSystemFont(14);
        ec.subtitleFont = Font.systemFont(12);
        ec.titleColor = danger;
        ec.subtitleColor = muted;
        errRow.dismissOnSelect = false;
        errRow.onSelect = async () => {
          await fetchStatsNow();
        };
        table.addRow(errRow);
      } else if (!statsCache || !Array.isArray(statsCache.courses) || statsCache.courses.length === 0) {
        const emptyRow = new UITableRow();
        emptyRow.height = 60;
        const ec = emptyRow.addText("No attendance records yet");
        ec.centerAligned();
        ec.titleFont = Font.systemFont(14);
        ec.titleColor = muted;
        table.addRow(emptyRow);
      } else {
        const sumRow = new UITableRow();
        sumRow.height = 42;
        sumRow.backgroundColor = segBg;
        const wkPart = todayCal.weekLabel ? ` · ${todayCal.weekLabel}` : "";
        const avgPart = statsCache.overallRatePercent != null ? ` · ${statsCache.overallRatePercent}% avg` : "";
        const sc = sumRow.addText(`${statsCache.semesterId || "Semester"}${wkPart}${avgPart} · ${statsCache.thresholdPercent || 80}% min`);
        sc.widthWeight = 78;
        sc.titleFont = Font.semiboldSystemFont(12);
        sc.titleColor = muted;
        if (typeof loadStats === "function") {
          const refBtn = sumRow.addButton("↻ Refresh");
          refBtn.rightAligned();
          refBtn.widthWeight = 22;
          refBtn.onTap = async () => {
            statsCache = null;
            await fetchStatsNow();
          };
        }
        table.addRow(sumRow);

        const thresh = statsCache.thresholdPercent || 80;
        for (const c of statsCache.courses) {
          const row = new UITableRow();
          row.height = String(c.title || "").length > 26 ? 74 : 66;
          const left = row.addText(c.title, c.meta);
          left.widthWeight = 52;
          left.titleFont = Font.semiboldSystemFont(14);
          left.subtitleFont = Font.systemFont(11);
          left.titleColor = ink;
          left.subtitleColor = muted;

          const barImg = drawStatsBarImage(c.ratePercent, c.rateTone, thresh);
          if (barImg) {
            const barCell = row.addImage(barImg);
            barCell.widthWeight = 20;
            barCell.centerAligned();
          }

          const right = row.addText(c.rateLabel, c.skipLabel);
          right.widthWeight = barImg ? 28 : 48;
          right.rightAligned();
          right.titleFont = Font.boldSystemFont(14);
          right.subtitleFont = Font.semiboldSystemFont(12);
          right.titleColor = toneColor(c.rateTone);
          right.subtitleColor = toneColor(c.skipTone);
          table.addRow(row);
        }
      }
    } else {
      const delta = activeDay === "yesterday" ? -1 : activeDay === "tomorrow" ? 1 : 0;
      const viewDateISO = offsetDateISO(todayISO, delta);
      const activeClasses = Array.isArray(dayCache[activeDay]) ? dayCache[activeDay] : [];
      const dayCal = getDateCalendarInfo(viewDateISO, calendar, activeClasses);

      // Date context sub-header row (matches Desktop & Android date strip)
      const dateRow = new UITableRow();
      dateRow.height = 34;
      dateRow.backgroundColor = segBg;
      const dateParts = [formatCompactDateIos(viewDateISO)];
      if (dayCal.weekLabel) dateParts.push(dayCal.weekLabel);
      if (dayCal.holiday) dateParts.push(dayCal.holiday);
      const dc = dateRow.addText(dateParts.join(" · "));
      dc.titleFont = Font.semiboldSystemFont(12);
      dc.titleColor = dayCal.holiday ? warn : muted;
      table.addRow(dateRow);

      if (dayLoading[activeDay]) {
        const loadRow = new UITableRow();
        loadRow.height = 60;
        const lc = loadRow.addText("Loading schedule…");
        lc.centerAligned();
        lc.titleFont = Font.systemFont(14);
        lc.titleColor = muted;
        table.addRow(loadRow);
      } else if (dayErrors[activeDay]) {
        const errRow = new UITableRow();
        errRow.height = 68;
        const ec = errRow.addText("Could not load schedule", `${dayErrors[activeDay]} · Tap to retry`);
        ec.titleFont = Font.semiboldSystemFont(14);
        ec.subtitleFont = Font.systemFont(12);
        ec.titleColor = danger;
        ec.subtitleColor = muted;
        errRow.dismissOnSelect = false;
        errRow.onSelect = async () => {
          await fetchDayNow(activeDay);
        };
        table.addRow(errRow);
      } else if (activeClasses.length === 0) {
        const emptyRow = new UITableRow();
        emptyRow.height = 68;
        const cell = dayCal.holiday
          ? emptyRow.addText(dayCal.holiday, "No classes")
          : emptyRow.addText("No classes");
        cell.centerAligned();
        cell.titleFont = dayCal.holiday ? Font.semiboldSystemFont(15) : Font.systemFont(15);
        cell.titleColor = dayCal.holiday ? warn : muted;
        if (dayCal.holiday) {
          cell.subtitleFont = Font.systemFont(13);
          cell.subtitleColor = muted;
        }
        table.addRow(emptyRow);
      } else {
        const nowParts = getMytParts();
        for (const c of activeClasses) {
          const courseTitle = `${c.courseCode || ""} ${c.courseName || "Class"}`.trim();
          const row = new UITableRow();
          row.height = courseTitle.length > 28 ? 74 : 66;
          const timeRange = `${c.startClassTime || "--:--"} – ${c.endClassTime || "--:--"}`;
          const room = c.roomName || c.roomNumber || "Campus";
          const mainCell = row.addText(courseTitle, `${timeRange} · ${room}`);
          mainCell.widthWeight = 70;
          mainCell.titleFont = Font.semiboldSystemFont(15);
          mainCell.subtitleFont = Font.systemFont(12);
          mainCell.titleColor = ink;
          mainCell.subtitleColor = muted;

          const dayOffset = activeDay === "tomorrow" ? 1 : activeDay === "yesterday" ? -1 : 0;
          const badgeInfo = classifyClassBadge(c, dayOffset, nowParts);
          const badgeCell = row.addText(badgeInfo.label);
          badgeCell.widthWeight = 30;
          badgeCell.rightAligned();
          badgeCell.titleFont = Font.semiboldSystemFont(13);
          const toneMap = { accent, warn, danger, info, muted };
          badgeCell.titleColor = toneMap[badgeInfo.tone] || muted;
          table.addRow(row);
        }
      }
    }

    if (offerWifiSettings && typeof Safari !== "undefined" && Safari.open) {
      const wifiRow = new UITableRow();
      wifiRow.height = 52;
      wifiRow.dismissOnSelect = true;
      const wifiCell = wifiRow.addText("Open Wi-Fi Settings");
      wifiCell.titleFont = Font.semiboldSystemFont(15);
      wifiCell.titleColor = accent;
      wifiRow.onSelect = () => Safari.open("App-Prefs:WIFI");
      table.addRow(wifiRow);
    }

    if (!hideHomeIcon && typeof Safari !== "undefined" && Safari.open) {
      const homeRow = new UITableRow();
      homeRow.height = 52;
      homeRow.dismissOnSelect = true;
      const homeCell = homeRow.addText("Add Home Screen Icon", "Opens Safari → Share → Add to Home Screen");
      homeCell.titleFont = Font.semiboldSystemFont(15);
      homeCell.subtitleFont = Font.systemFont(12);
      homeCell.titleColor = accent;
      homeCell.subtitleColor = muted;
      homeRow.onSelect = () => {
        if (typeof onHomeIconTapped === "function") {
          try { onHomeIconTapped(); } catch {}
        }
        Safari.open("https://xmum-att.vercel.app/run");
      };
      table.addRow(homeRow);
    }

    if (typeof onSwitchAccount === "function") {
      const acctRow = new UITableRow();
      acctRow.height = 54;
      acctRow.dismissOnSelect = true;
      const acctCell = acctRow.addText("Accounts", "Switch, add, or delete saved accounts");
      acctCell.titleFont = Font.semiboldSystemFont(15);
      acctCell.subtitleFont = Font.systemFont(12);
      acctCell.titleColor = ink;
      acctCell.subtitleColor = muted;
      acctRow.onSelect = () => {
        requestedAccountAction = true;
      };
      table.addRow(acctRow);
    }
  };

  while (true) {
    rebuild();
    sheetPresented = true;
    try {
      await table.present(false);
    } finally {
      sheetPresented = false;
    }
    if (requestedAccountAction && typeof onSwitchAccount === "function") {
      requestedAccountAction = false;
      const res = await onSwitchAccount();
      if (res && res.action === "back") {
        continue;
      }
    }
    break;
  }
  return true;
}

async function notifyAndOutput(
  title,
  body,
  interactive,
  {
    offerWifiSettings = false,
    classes = null,
    onSwitchAccount = null,
    wifiSsid = "",
    username = "",
    loadDay = null,
    loadStats = null,
    calendar = null,
    hideHomeIcon = false,
    onHomeIconTapped = null,
    skipLocalNotification = false,
  } = {}
) {
  if (!skipLocalNotification) {
    const n = new Notification();
    n.title = title;
    n.body = body;
    await n.schedule().catch(() => {});
  }

  if (typeof Script !== "undefined" && Script.setShortcutOutput) {
    Script.setShortcutOutput(skipLocalNotification ? String(body || title) : `${title}: ${body}`);
  }
  if (interactive) {
    const shownSheet = await presentIosSheet(title, body, {
      classes,
      offerWifiSettings,
      onSwitchAccount,
      wifiSsid,
      username,
      loadDay,
      loadStats,
      calendar,
      hideHomeIcon,
      onHomeIconTapped,
    }).catch(() => false);
    if (!shownSheet) {
      const a = new Alert();
      a.title = title;
      a.message = body;
      if (offerWifiSettings && typeof Safari !== "undefined" && Safari.open) {
        a.addAction("Open Wi-Fi Settings");
      }
      a.addCancelAction("OK");
      const idx = await a.presentAlert();
      if (offerWifiSettings && idx === 0 && typeof Safari !== "undefined" && Safari.open) {
        Safari.open("App-Prefs:WIFI");
      }
    }
  }
}

async function executeAttendanceFlow(opts, deps) {
  const {
    creds,
    interactive = false,
    loginCas,
    fetchSemester,
    fetchClasses,
    submitAttendance,
    promptPin,
    promptUpdateCreds,
    notify,
    setShortcutOutput,
    loadCache,
    saveCache,
    fetchRoomAps,
    postRoomAp,
    nowDate = () => new Date(),
    sleepFn = sleepMs,
  } = deps;

  const isHudOnly = opts.mode === "hud";
  const isSmart = opts.mode === "smart";
  const hudEnabled = Boolean(opts.showAp || deps.hudEnabled);
  const attempt = Math.max(1, Number(opts.attempt) || 1);
  const maxAttempts = Math.max(1, Number(opts.maxAttempts) || (isSmart ? 2 : 1));
  const isFinalAttempt = !isSmart || attempt >= maxAttempts;
  const hasWifiInfo = Boolean(opts.ssid || opts.bssid || opts.signalPct != null);
  const wifi = {
    ssid: opts.ssid,
    bssid: opts.bssid,
    band: opts.band,
    rssiDbm: opts.rssiDbm,
    signalPct: opts.signalPct,
  };
  const apDeps = {
    loadCache,
    saveCache,
    fetchRoomAps,
    postRoomAp,
    syncAp: opts.syncAp,
    registryUrl: opts.registryUrl,
  };
  const withHudLine = (body, apMatch, roomLabel = "") => {
    if (!hudEnabled || !hasWifiInfo) return body;
    return `${body}\nAP: ${formatApHudSummary(apMatch, wifi, roomLabel)}`;
  };

  let pinCode = opts.pin || "";
  const fastVerify = deps.fastVerify !== false;
  const loadSession = typeof deps.loadSession === "function" ? deps.loadSession : null;
  const saveSession = typeof deps.saveSession === "function" ? deps.saveSession : null;
  const clearSession = typeof deps.clearSession === "function" ? deps.clearSession : null;

  try {
    const netAttempts = isSmart && attempt === 1 ? 1 : isHudOnly ? 1 : 3;
    const cached = loadSession ? loadSession(creds.username) : null;
    let session = cached && cached.session ? cached.session : null;
    let semesterId = cached && cached.semesterId ? String(cached.semesterId) : "";
    let usedCachedSession = Boolean(session);

    if (!session) {
      session = await withNetworkRetry(() => loginCas(creds.username, creds.password), {
        attempts: netAttempts,
        baseDelayMs: 1500,
        sleepFn,
      });
    }
    if (!semesterId) {
      try {
        semesterId = await fetchSemester(session);
      } catch (semErr) {
        if (usedCachedSession && isSessionExpiredError(semErr)) {
          session = await withNetworkRetry(() => loginCas(creds.username, creds.password), {
            attempts: netAttempts,
            baseDelayMs: 1500,
            sleepFn,
          });
          usedCachedSession = false;
          semesterId = await fetchSemester(session);
        } else {
          throw semErr;
        }
      }
    }
    if (saveSession && (!cached || !cached.session || !cached.semesterId)) {
      try {
        saveSession(creds.username, session, semesterId);
      } catch {}
    }

    const nowPartsEarly = getMytParts(nowDate());
    const cachedOpenCls = cached && cached.openClass && typeof cached.openClass === "object" ? cached.openClass : null;
    if (
      !isHudOnly &&
      !interactive &&
      session &&
      semesterId &&
      cachedOpenCls &&
      isOpenForStudent(cachedOpenCls, nowPartsEarly)
    ) {
      let allowSpeculative = true;
      let specApMatch = null;
      if (isSmart || hasWifiInfo) {
        specApMatch = await checkRoomApMatch(cachedOpenCls.roomName || "", wifi, { ...apDeps, syncAp: false }).catch(() => null);
        if (specApMatch && (specApMatch.status === "different_ap" || specApMatch.status === "off_campus")) {
          allowSpeculative = false;
        }
      }
      if (allowSpeculative) {
        const specPayload = {
          menuType: "4",
          settingId: String(cachedOpenCls.settingId),
          roomNumber: String(cachedOpenCls.roomNumber || cachedOpenCls.roomIdRanges || ""),
          studentId: creds.username,
          attendanceStatus: "1",
          modifySource: "2",
        };
        if (pinCode) specPayload.quickResponse = pinCode;
        try {
          const specRes = await submitAttendance(session, specPayload);
          const specRejected = !specRes || (specRes.meta && specRes.meta.success === false) || specRes.data === false;
          const specOk =
            !specRejected &&
            ((specRes && specRes.meta && specRes.meta.success === true) ||
              (specRes && specRes.data === true) ||
              String((specRes && specRes.meta && specRes.meta.statusCode) || "").trim() === "200");
          if (specOk) {
            if (saveSession) {
              try {
                saveSession(creds.username, session, semesterId, { clearOpenClass: true });
              } catch {}
            }
            const courseLbl = `${cachedOpenCls.courseCode || ""} ${cachedOpenCls.courseName || "Class"}`.trim();
            const roomLbl = cachedOpenCls.roomName || cachedOpenCls.roomNumber || "Campus";
            const okMatch =
              specApMatch && specApMatch.matched
                ? specApMatch
                : { status: "matched", matched: true, roomName: cachedOpenCls.roomName || "" };
            const body = withHudLine(`Signed in: ${courseLbl} (${roomLbl})`, okMatch, roomLbl);
            const signedRow = { ...cachedOpenCls, attendanceStatus: "1", signInStatus: "1" };
            await Promise.all([
              notify("XMUM Attendance ✅", body, interactive, { classes: [signedRow] }),
              reportVerifiedRoomAp(cachedOpenCls.roomName || "", wifi, apDeps).catch(() => {}),
            ]);
            return { outcome: "signed_in", apMatch: okMatch, classes: [signedRow], output: `XMUM Attendance ✅: ${body}` };
          }
        } catch (specErr) {
          if (specErr && specErr.code === "ACAD_INVALID_LOGIN") throw specErr;
        }
        if (saveSession) {
          try {
            saveSession(creds.username, session, semesterId, { clearOpenClass: true });
          } catch {}
        }
      }
    }

    let calPromise =
      interactive && typeof deps.fetchAcademicCalendar === "function"
        ? Promise.resolve(deps.fetchAcademicCalendar(session, semesterId)).catch(() => null)
        : Promise.resolve(null);

    let classes;
    try {
      classes = await withNetworkRetry(() => fetchClasses(session, semesterId), {
        attempts: usedCachedSession ? 1 : netAttempts,
        baseDelayMs: 1200,
        sleepFn,
      });
    } catch (clsErr) {
      if (usedCachedSession && !isRetryableNetworkError(clsErr)) {
        session = await withNetworkRetry(() => loginCas(creds.username, creds.password), {
          attempts: netAttempts,
          baseDelayMs: 1500,
          sleepFn,
        });
        usedCachedSession = false;
        if (!semesterId) semesterId = await fetchSemester(session);
        if (saveSession) {
          try {
            saveSession(creds.username, session, semesterId);
          } catch {}
        }
        calPromise =
          interactive && typeof deps.fetchAcademicCalendar === "function"
            ? Promise.resolve(deps.fetchAcademicCalendar(session, semesterId)).catch(() => null)
            : Promise.resolve(null);
        classes = await withNetworkRetry(() => fetchClasses(session, semesterId), {
          attempts: netAttempts,
          baseDelayMs: 1200,
          sleepFn,
        });
      } else {
        throw clsErr;
      }
    }
    const nowParts = getMytParts(nowDate());
    const open = prioritizeOpenClasses(
      classes.filter((c) => isOpenForStudent(c, nowParts)),
      nowParts.timeHHMM
    );

    if (isHudOnly) {
      const { timeHHMM } = nowParts;
      const targetCls =
        open[0] ||
        classes.find((c) => isClassActiveNow(c, timeHHMM)) ||
        classes.find((c) => String(c.endClassTime || "") >= timeHHMM) ||
        classes[0] ||
        null;
      const targetRoom = (targetCls && targetCls.roomName) || "";
      const targetCourse = targetCls ? `${targetCls.courseCode || ""} ${targetCls.courseName || ""}`.trim() : "";
      const apMatch = await checkRoomApMatch(targetRoom, wifi, apDeps);
      const summary = formatApHudSummary(apMatch, wifi, targetRoom);
      const title =
        apMatch.status === "matched"
          ? "XMUM AP Radar ✅"
          : apMatch.status === "different_ap"
          ? "XMUM AP Radar ⚠️"
          : apMatch.status === "off_campus"
          ? "XMUM AP Radar ❌"
          : "XMUM AP Radar";
      const coursePart = targetCourse ? `${targetCourse}${open.length > 0 ? " (OPEN)" : ""}\n` : "";
      const knownPart = typeof apMatch.knownCount === "number" && targetRoom ? ` · Mapped APs: ${apMatch.knownCount}` : "";
      const body = `${coursePart}${summary}${knownPart}`;
      await notify(title, body, interactive, { offerWifiSettings: apMatch.status === "off_campus" });
      return { outcome: "hud", apMatch, output: `${title}: ${body}` };
    }

    const loadDay =
      typeof deps.fetchClassesForDate === "function"
        ? async (dayKey) => {
            const todayISO = getMytParts(nowDate()).dateISO;
            const delta = dayKey === "yesterday" ? -1 : dayKey === "tomorrow" ? 1 : 0;
            return deps.fetchClassesForDate(session, semesterId, offsetDateISO(todayISO, delta));
          }
        : null;
    const loadStats =
      typeof deps.fetchAttendanceSummary === "function"
        ? () => deps.fetchAttendanceSummary(session, semesterId)
        : null;
    const getSheetMeta = async () => ({
      onSwitchAccount: deps.onSwitchAccount,
      wifiSsid: wifi.ssid || "",
      username: creds.username || "",
      loadDay,
      loadStats,
      calendar: await calPromise,
    });

    if (open.length === 0) {
      const { dateISO: todayISO, timeHHMM } = nowParts;
      const nowM = toMinutes(timeHHMM);
      const isSameDay = (c) => {
        const arr = String((c && c.arrangeDate) || "").trim().slice(0, 10);
        return !arr || arr === todayISO;
      };
      const hasUnsignedNow = classes.some((c) => {
        if (!isSameDay(c) || isSignedIn(c) || isClassEnded(c, nowParts) || isNotApplicable(c) || isOnLeave(c) || isTruthyFlag(c.teacherMarkedAbsentLocked)) {
          return false;
        }
        const sM = toMinutes(c.startClassTime || c.startTime || "");
        const eM = toMinutes(c.endClassTime || c.endTime || "");
        return nowM >= 0 && sM >= 0 && eM >= 0 && sM <= nowM && nowM <= eM;
      });
      const activeSigned = hasUnsignedNow
        ? null
        : classes.find((c) => isSameDay(c) && isClassActiveNow(c, timeHHMM) && isSignedIn(c));
      if (activeSigned) {
        const hudMatch = hudEnabled && hasWifiInfo ? await checkRoomApMatch(activeSigned.roomName || "", wifi, apDeps).catch(() => null) : null;
        const label = `${activeSigned.courseCode || ""} ${activeSigned.courseName || ""}`.trim();
        const body = withHudLine(`Already signed in: ${label}`, hudMatch, activeSigned.roomName || "");
        const sheetMeta = await getSheetMeta();
        await Promise.all([
          notify("XMUM Attendance ✅", body, interactive, { classes, ...sheetMeta }),
          reportVerifiedRoomAp(activeSigned.roomName || "", wifi, apDeps).catch(() => {}),
        ]);
        return { outcome: "already_signed_in", classes, output: `XMUM Attendance ✅: ${body}` };
      }
      const nextCls = classes.find((c) => String(c.endClassTime || "") >= timeHHMM) || classes[0] || null;
      const nextRoom = (nextCls && nextCls.roomName) || "";
      const hudMatch = hudEnabled && hasWifiInfo ? await checkRoomApMatch(nextRoom, wifi, apDeps).catch(() => null) : null;
      const idleSummary = summarizeTodayStatus(classes, nowParts);
      const idleLine = idleSummary === "No open attendance" ? "No open attendance slot right now." : `${idleSummary}.`;
      const body = withHudLine(idleLine, hudMatch, nextRoom);
      const sheetMeta = await getSheetMeta();
      await notify("XMUM Attendance", body, interactive, { classes, ...sheetMeta });
      return { outcome: "no_open_class", classes, output: `XMUM Attendance: ${body}` };
    }

    let orderedOpen = open.slice();
    let apMatch = null;
    if (isSmart || hasWifiInfo) {
      apMatch = await checkRoomApMatch(orderedOpen[0].roomName || "", wifi, apDeps);
      if (orderedOpen.length > 1 && (!apMatch || !apMatch.matched)) {
        for (let i = 1; i < orderedOpen.length; i++) {
          const altMatch = await checkRoomApMatch(orderedOpen[i].roomName || "", wifi, apDeps).catch(() => null);
          if (altMatch && altMatch.matched) {
            const [picked] = orderedOpen.splice(i, 1);
            orderedOpen.unshift(picked);
            apMatch = altMatch;
            break;
          }
        }
      }
    }

    const cls = orderedOpen[0];
    const roomLabel = cls.roomName || cls.roomNumber || "Campus";

    if (isSmart && apMatch) {
      if (!isFinalAttempt) {
        if (attempt === 1 && !apMatch.matched) {
          if (saveSession) {
            try {
              saveSession(creds.username, session, semesterId, { openClass: cls });
            } catch {}
          }
          if (setShortcutOutput) setShortcutOutput(REFRESH_WIFI_TOKEN);
          return { outcome: "refresh_wifi", reason: apMatch.status, apMatch, output: REFRESH_WIFI_TOKEN };
        }
        // Recheck Room AP after Wi-Fi refresh: if still stuck on a different AP or off-campus, refresh again.
        if (attempt > 1 && (apMatch.status === "different_ap" || apMatch.status === "off_campus")) {
          if (saveSession) {
            try {
              saveSession(creds.username, session, semesterId, { openClass: cls });
            } catch {}
          }
          if (setShortcutOutput) setShortcutOutput(REFRESH_WIFI_TOKEN);
          return { outcome: "refresh_wifi", reason: `recheck_${apMatch.status}`, apMatch, output: REFRESH_WIFI_TOKEN };
        }
      } else if (apMatch.status === "off_campus") {
        const curNet = wifi.ssid ? `currently on ${wifi.ssid}` : "Wi-Fi disconnected";
        const detail = withHudLine(
          `Not on Student / Student-5G Wi-Fi (${curNet}). Connect to Student Wi-Fi in ${roomLabel} and try again.`,
          apMatch,
          roomLabel
        );
        const sheetMeta = await getSheetMeta();
        await notify("XMUM Attendance ❌", detail, interactive, {
          offerWifiSettings: true,
          classes,
          ...sheetMeta,
        });
        return { outcome: "failed", reason: "off_campus", apMatch, output: `XMUM Attendance ❌: ${detail}` };
      }
    }

    const isRejected = (r) => !r || (r.meta && r.meta.success === false) || r.data === false;
    const isCleanSubmitOk = (r) =>
      !isRejected(r) &&
      ((r && r.meta && r.meta.success === true) ||
        (r && r.data === true) ||
        String((r && r.meta && r.meta.statusCode) || "").trim() === "200");
    let primaryMsg = "";
    let primaryRefreshed = null;
    let primaryRefreshedList = [];

    for (let idx = 0; idx < orderedOpen.length; idx++) {
      const candidate = orderedOpen[idx];
      const candCourseLabel = `${candidate.courseCode || ""} ${candidate.courseName || "Class"}`.trim();
      const candRoomLabel = candidate.roomName || candidate.roomNumber || "Campus";
      const submitPayload = {
        menuType: "4",
        settingId: String(candidate.settingId),
        roomNumber: String(candidate.roomNumber || candidate.roomIdRanges || ""),
        studentId: creds.username,
        attendanceStatus: "1",
        modifySource: "2",
      };
      if (pinCode) submitPayload.quickResponse = pinCode;

      let res;
      try {
        res = await submitAttendance(session, submitPayload);
      } catch (subErr) {
        if (usedCachedSession && isSessionExpiredError(subErr)) {
          session = await withNetworkRetry(() => loginCas(creds.username, creds.password), {
            attempts: netAttempts,
            baseDelayMs: 1500,
            sleepFn,
          });
          usedCachedSession = false;
          if (saveSession) {
            try {
              saveSession(creds.username, session, semesterId);
            } catch {}
          }
          res = await submitAttendance(session, submitPayload);
        } else {
          throw subErr;
        }
      }
      let msg = (res && res.meta && res.meta.message) || "";

      if (isRejected(res) && !pinCode && interactive && PIN_ERROR_RE.test(msg) && promptPin) {
        const entered = await promptPin(candCourseLabel);
        if (entered) {
          pinCode = entered;
          submitPayload.quickResponse = pinCode;
          res = await submitAttendance(session, submitPayload);
          msg = (res && res.meta && res.meta.message) || "";
        }
      }

      const submittedOk = isCleanSubmitOk(res);
      let refreshed = null;
      let refreshedList = [];
      let verified = false;
      if (fastVerify && submittedOk) {
        refreshedList = classes.map((item) =>
          String(item && item.settingId || "") === String(candidate.settingId)
            ? { ...item, attendanceStatus: "1", signInStatus: "1" }
            : item
        );
      } else {
        refreshed = await fetchClasses(session, semesterId).catch(() => null);
        refreshedList = Array.isArray(refreshed) ? refreshed : [];
        verified = refreshedList.some((r) => String(r.settingId || "") === String(candidate.settingId) && isSignedIn(r));
      }
      const ok = verified || submittedOk;

      if (ok) {
        if (saveSession) {
          try {
            saveSession(creds.username, session, semesterId, { clearOpenClass: true });
          } catch {}
        }
        const okMatch =
          idx === 0 && apMatch && apMatch.matched
            ? apMatch
            : { status: "matched", matched: true, roomName: candidate.roomName || "" };
        const body = withHudLine(`Signed in: ${candCourseLabel} (${candRoomLabel})`, okMatch, candRoomLabel);
        const finalList = refreshedList.length > 0 ? refreshedList : classes;
        const sheetMeta = await getSheetMeta();
        await Promise.all([
          notify("XMUM Attendance ✅", body, interactive, { classes: finalList, ...sheetMeta }),
          reportVerifiedRoomAp(candidate.roomName || "", wifi, apDeps).catch(() => {}),
        ]);
        return { outcome: "signed_in", apMatch: okMatch, classes: finalList, output: `XMUM Attendance ✅: ${body}` };
      }

      if (idx === 0) {
        primaryMsg = msg;
        primaryRefreshed = refreshed;
        primaryRefreshedList = refreshedList;
      }
      if (PIN_ERROR_RE.test(msg)) {
        primaryMsg = msg;
        primaryRefreshed = refreshed;
        primaryRefreshedList = refreshedList;
        break;
      }
    }

    const msg = primaryMsg;
    const refreshed = primaryRefreshed;
    const refreshedList = primaryRefreshedList;
    const isPinFail = PIN_ERROR_RE.test(msg) && !EXPLICIT_CLOSED_RE.test(msg);
    const closedByPortal =
      Array.isArray(refreshed) &&
      refreshed.length > 0 &&
      !isPinFail &&
      !refreshedList.some((r) => isOpenForStudent(r, nowParts));
    const closedByMsg = isClosedOrEndedError(msg);

    if (closedByPortal) {
      if (saveSession) {
        try {
          saveSession(creds.username, session, semesterId, { clearOpenClass: true });
        } catch {}
      }
      const idleSummary = summarizeTodayStatus(refreshedList, nowParts);
      const body = withHudLine(
        idleSummary === "No open attendance" ? (msg || "Attendance closed.") : `${idleSummary}.`,
        apMatch,
        roomLabel
      );
      const sheetMeta = await getSheetMeta();
      await notify("XMUM Attendance", body, interactive, { classes: refreshedList, ...sheetMeta });
      return { outcome: "no_open_class", reason: "closed", classes: refreshedList, output: `XMUM Attendance: ${body}` };
    }

    // In smart mode before the final attempt, if check-in still failed while the slot remains open
    // (and not a PIN or closed/ended error), return REFRESH_WIFI so Shortcuts cycles Wi-Fi and rechecks on a fresh AP.
    if (isSmart && !isFinalAttempt && !isPinFail && !closedByMsg) {
      const stillOpen =
        refreshed === null ||
        refreshedList.some((r) => String(r.settingId || "") === String(cls.settingId) && isOpenForStudent(r, nowParts));
      if (stillOpen) {
        if (saveSession) {
          try {
            saveSession(creds.username, session, semesterId, { openClass: cls });
          } catch {}
        }
        if (setShortcutOutput) setShortcutOutput(REFRESH_WIFI_TOKEN);
        const reason = apMatch && apMatch.matched ? "submit_rejected_on_matched_ap" : "submit_rejected_recheck";
        return { outcome: "refresh_wifi", reason, apMatch, output: REFRESH_WIFI_TOKEN };
      }
    }

    if (closedByMsg && saveSession) {
      try {
        saveSession(creds.username, session, semesterId, { clearOpenClass: true });
      } catch {}
    }

    let errDetail = msg || "Check that your iPhone is connected to Student / Student-5G Wi-Fi inside the classroom.";
    if (!isPinFail && !closedByMsg && apMatch && apMatch.status === "different_ap") {
      errDetail = msg
        ? `${msg} (Still on different Wi-Fi AP ${apMatch.bssid} instead of ${roomLabel}.)`
        : `Still on different Wi-Fi AP (${apMatch.bssid}) instead of ${roomLabel} — move closer or retry.`;
    }
    errDetail = withHudLine(errDetail, apMatch, roomLabel);
    const sheetMeta = await getSheetMeta();
    await notify("XMUM Attendance ❌", errDetail, interactive, {
      offerWifiSettings: !isPinFail && !closedByMsg,
      classes: refreshedList.length > 0 ? refreshedList : classes,
      ...sheetMeta,
    });
    return { outcome: "failed", apMatch, output: `XMUM Attendance ❌: ${errDetail}` };
  } catch (err) {
    if (err && err.code === "ACAD_INVALID_LOGIN") {
      if (clearSession) {
        try {
          clearSession(creds.username);
        } catch {}
      }
      if (interactive && promptUpdateCreds) {
        await promptUpdateCreds(creds.username);
        if (setShortcutOutput) setShortcutOutput("XMUM Attendance ❌: CAS login failed");
      } else {
        await notify("XMUM Attendance ❌", err.message || "CAS login failed.", interactive);
      }
      return { outcome: "auth_error", output: `XMUM Attendance ❌: ${err.message || "CAS login failed."}` };
    }

    // In smart mode before the final attempt, a network error (e.g. Wi-Fi Off) triggers Shortcuts to cycle Wi-Fi.
    if (isSmart && !isFinalAttempt && isRetryableNetworkError(err)) {
      if (setShortcutOutput) setShortcutOutput(REFRESH_WIFI_TOKEN);
      return { outcome: "refresh_wifi", reason: "network_error", output: REFRESH_WIFI_TOKEN };
    }

    const errMsg = (err && err.message) || "Unexpected error";
    await notify("XMUM Attendance ❌", errMsg, interactive, {
      offerWifiSettings: isRetryableNetworkError(err) || /wifi|host|connect/i.test(errMsg),
    });
    return { outcome: "error", output: `XMUM Attendance ❌: ${errMsg}` };
  }
}

async function runScriptable() {
  const rawParam = typeof args !== "undefined" ? args.shortcutParameter : undefined;
  const opts = parseShortcutParam(rawParam);
  const interactive = typeof config !== "undefined" ? Boolean(config.runsInApp) : true;
  const setShortcutOutput = (val) => {
    if (typeof Script !== "undefined" && Script.setShortcutOutput) {
      Script.setShortcutOutput(val);
    }
  };

  if (opts.hudToggle === "on") {
    Keychain.set(KEY_AP_HUD, "1");
    await notifyAndOutput("XMUM Attendance", "Live AP visibility enabled (this iPhone only).", interactive);
    Script.complete();
    return;
  }
  if (opts.hudToggle === "off") {
    if (Keychain.contains(KEY_AP_HUD)) Keychain.remove(KEY_AP_HUD);
    await notifyAndOutput("XMUM Attendance", "Live AP visibility disabled.", interactive);
    Script.complete();
    return;
  }

  const metaStore = createScriptableJsonStore(META_FILENAME);

  if (opts.mode === "update") {
    const upd = await checkAndApplySelfUpdate({
      force: true,
      loadMeta: () => metaStore.load(),
      saveMeta: (d) => metaStore.save(d),
    });
    if (upd.updated) {
      await notifyAndOutput(
        "XMUM Attendance Updated",
        `Updated to v${upd.version}. Keychain login preserved — run again to use the new version.`,
        interactive
      );
    } else if (upd.reason === "up_to_date") {
      await notifyAndOutput("XMUM Attendance", `Already up to date (v${SCRIPT_VERSION}).`, interactive);
    } else {
      await notifyAndOutput("XMUM Attendance", `Could not update right now (${upd.reason}).`, interactive);
    }
    Script.complete();
    return;
  }

  const hudEnabled = Keychain.contains(KEY_AP_HUD) && Keychain.get(KEY_AP_HUD) === "1";
  const metaInitial = metaStore.load();
  if (opts.fromHome && !metaInitial.homeIconAdded) {
    metaStore.save({ ...metaInitial, homeIconAdded: true });
  }
  const hideHomeIcon = Boolean(opts.fromHome || metaInitial.homeIconAdded);
  const accountStore = createKeychainAccountStore();

  let creds = await ensureCredentials(opts.reset, { interactive, store: accountStore });
  if (!creds) {
    if (interactive) await notifyAndOutput("XMUM Attendance", "Setup cancelled.", false);
    else setShortcutOutput("NEED_LOGIN");
    Script.complete();
    return;
  }

  const apCache = createScriptableApCache();
  const sessionStore = createSessionCacheStore();
  let flowResult = null;
  while (creds) {
    let nextCreds = null;
    flowResult = await executeAttendanceFlow(opts, {
      creds,
      interactive,
      hudEnabled,
      loginCas: loginCasScriptable,
      fetchSemester: fetchSemesterId,
      fetchClasses: fetchTodayClasses,
      fetchClassesForDate,
      fetchAttendanceSummary: fetchAttendanceSummaryScriptable,
      fetchAcademicCalendar,
      loadSession: (u) => sessionStore.load(u, Date.now(), getMytParts().dateISO),
      saveSession: (u, s, sem, extraOpts) => sessionStore.save(u, s, sem, Date.now(), extraOpts || {}),
      clearSession: (u) => sessionStore.clear(u),
      submitAttendance: (session, payload) =>
        acadApi(session, "/mobile/api/jwxt-ktkq/mobile/attendanceStudent/updateStuAttendance", "POST", payload),
      promptPin: async (courseLabel) => {
        const pinAlert = new Alert();
        pinAlert.title = "Attendance PIN";
        pinAlert.message = courseLabel;
        pinAlert.addTextField("PIN", "");
        pinAlert.addAction("Sign In");
        pinAlert.addCancelAction("Cancel");
        if ((await pinAlert.presentAlert()) === -1) return "";
        return (pinAlert.textFieldValue(0) || "").trim();
      },
      promptUpdateCreds: async (username) => {
        const retry = new Alert();
        retry.title = "Login Failed";
        retry.message = "Update saved Keychain login?";
        retry.addAction("Update");
        retry.addCancelAction("Close");
        if ((await retry.presentAlert()) === 0) {
          const updated = await promptCredentials(username, accountStore);
          if (updated) nextCreds = updated;
        }
      },
      onSwitchAccount: async () => {
        const picked = await presentAccountManager({ allowCancel: true, store: accountStore });
        if (picked && picked.action === "switched" && picked.creds) {
          nextCreds = picked.creds;
        }
        return picked;
      },
      notify: (title, body, isInteractive, extra = {}) =>
        notifyAndOutput(title, body, isInteractive, {
          ...extra,
          hideHomeIcon,
          onHomeIconTapped: () => metaStore.save({ ...metaStore.load(), homeIconAdded: true }),
          skipLocalNotification: !isInteractive && Boolean(opts.shortcutNotifies),
        }),
      setShortcutOutput,
      loadCache: () => apCache.load(),
      saveCache: (data) => apCache.save(data),
      fetchRoomAps: fetchRoomApsScriptable,
      postRoomAp: postRoomApScriptable,
    });
    if (nextCreds) {
      creds = nextCreds;
      continue;
    }
    break;
  }

  // Never slow down or interfere with intermediate REFRESH_WIFI passes
  if (!flowResult || flowResult.outcome !== "refresh_wifi") {
    const mergeSaveMeta = (d) => metaStore.save({ ...metaStore.load(), ...d });
    const [, upd] = await Promise.all([
      sendActiveHeartbeat({
        syncAp: opts.syncAp,
        registryUrl: opts.registryUrl,
        loadMeta: () => metaStore.load(),
        saveMeta: mergeSaveMeta,
      }).catch(() => {}),
      checkAndApplySelfUpdate({
        force: false,
        loadMeta: () => metaStore.load(),
        saveMeta: mergeSaveMeta,
      }).catch(() => null),
    ]);
    if (upd && upd.updated) {
      const n = new Notification();
      n.title = "XMUM Attendance Updated";
      n.body = `Auto-updated to v${upd.version} (Keychain login preserved).`;
      await n.schedule().catch(() => {});
    }
  }
  Script.complete();
}

if (typeof Request !== "undefined" && typeof Keychain !== "undefined") {
  runScriptable();
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    SCRIPT_VERSION,
    AP_REGISTRY_URL,
    REFRESH_WIFI_TOKEN,
    encryptCasPassword,
    toFormBody,
    getStatusCode,
    isNotApplicable,
    isOnLeave,
    isAttendanceClosed,
    isClassTimeEnded,
    isClassEnded,
    isClosedOrEndedError,
    isOpenForStudent,
    classifyClassBadge,
    summarizeTodayStatus,
    assertAcadMetaOk,
    prioritizeOpenClasses,
    isSignedIn,
    isCampusSsid,
    normalizeRoomName,
    normalizeBssid,
    rssiToSignalPct,
    inferWifiBand,
    parseShortcutParam,
    formatApHudSummary,
    parseVersion,
    isNewerVersion,
    isAllowedUpdateUrl,
    isValidScriptPayload,
    checkAndApplySelfUpdate,
    sendActiveHeartbeat,
    isRetryableNetworkError,
    withNetworkRetry,
    recordLocalRoomApInCache,
    mergeRemoteRoomApsInCache,
    checkRoomApMatch,
    reportVerifiedRoomAp,
    parseAcademicCalendar,
    getDateCalendarInfo,
    absorbResponseCookies,
    formatCompactDateIos,
    computeAttendanceSummary,
    createKeychainAccountStore,
    createSessionCacheStore,
    isSessionExpiredError,
    ensureCredentials,
    executeAttendanceFlow,
  };
}

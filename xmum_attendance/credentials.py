"""Local-only credential storage (Windows DPAPI on Win10/11; chmod 600 env file on macOS/Linux)."""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import json
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ._platform import app_data_path, atomic_write_json, run_cmd

KEYCHAIN_SERVICE = "xmum-attendance"
WIFI_KEYCHAIN_SERVICE = "xmum-attendance-wifi"
_KEYCHAIN_B64_PREFIX = "xmum-b64:"
_ACCT_RE = re.compile(r'"acct"<blob>="([^"]+)"')
_SCHEDULE_CACHE_LOCK = threading.Lock()
_SESSION_CACHE_LOCK = threading.Lock()
_KEYCHAIN_CACHE_LOCK = threading.RLock()
_KEYCHAIN_MEM_CACHE: Dict[Tuple[str, str], Tuple[str, str]] = {}
_KEYCHAIN_ANY_CACHE: Dict[str, Tuple[str, str]] = {}
_LEGACY_MIGRATION_DONE: set[Tuple[str, str]] = set()
_SEC_FRAMEWORK_CTX: Optional[Dict[str, Any]] = None
_SEC_FRAMEWORK_LOCK = threading.Lock()
_SEC_INTERACTION_LOCK = threading.Lock()
_ERR_SEC_SUCCESS = 0
_ERR_SEC_INTERACTION_NOT_ALLOWED = -25308


def _get_macos_security_ctx() -> Optional[Dict[str, Any]]:
    """Lazily load macOS Security.framework + CoreFoundation ctypes bindings for ~2ms native Keychain access."""
    global _SEC_FRAMEWORK_CTX
    if sys.platform != "darwin":
        return None
    if _SEC_FRAMEWORK_CTX is not None:
        return _SEC_FRAMEWORK_CTX
    with _SEC_FRAMEWORK_LOCK:
        if _SEC_FRAMEWORK_CTX is not None:
            return _SEC_FRAMEWORK_CTX
        try:
            cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            sec = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/Security.framework/Security")

            cf_str = cf.CFStringCreateWithCString
            cf_str.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
            cf_str.restype = ctypes.c_void_p

            cf_str_len = cf.CFStringGetLength
            cf_str_len.argtypes = [ctypes.c_void_p]
            cf_str_len.restype = ctypes.c_long

            cf_str_get_cstr = cf.CFStringGetCString
            cf_str_get_cstr.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
            cf_str_get_cstr.restype = ctypes.c_bool

            cf_get_type_id = cf.CFGetTypeID
            cf_get_type_id.argtypes = [ctypes.c_void_p]
            cf_get_type_id.restype = ctypes.c_ulong

            cf_str_type_id = cf.CFStringGetTypeID
            cf_str_type_id.argtypes = []
            cf_str_type_id.restype = ctypes.c_ulong

            cf_arr_type_id = cf.CFArrayGetTypeID
            cf_arr_type_id.argtypes = []
            cf_arr_type_id.restype = ctypes.c_ulong

            cf_arr_count = cf.CFArrayGetCount
            cf_arr_count.argtypes = [ctypes.c_void_p]
            cf_arr_count.restype = ctypes.c_long

            cf_arr_val = cf.CFArrayGetValueAtIndex
            cf_arr_val.argtypes = [ctypes.c_void_p, ctypes.c_long]
            cf_arr_val.restype = ctypes.c_void_p

            cf_data_create = cf.CFDataCreate
            cf_data_create.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long]
            cf_data_create.restype = ctypes.c_void_p

            cf_data_len = cf.CFDataGetLength
            cf_data_len.argtypes = [ctypes.c_void_p]
            cf_data_len.restype = ctypes.c_long

            cf_data_ptr = cf.CFDataGetBytePtr
            cf_data_ptr.argtypes = [ctypes.c_void_p]
            cf_data_ptr.restype = ctypes.POINTER(ctypes.c_ubyte)

            cf_dict_new = cf.CFDictionaryCreateMutable
            cf_dict_new.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p]
            cf_dict_new.restype = ctypes.c_void_p

            cf_dict_set = cf.CFDictionarySetValue
            cf_dict_set.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]

            cf_dict_get = cf.CFDictionaryGetValue
            cf_dict_get.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            cf_dict_get.restype = ctypes.c_void_p

            cf_release = cf.CFRelease
            cf_release.argtypes = [ctypes.c_void_p]

            sec_copy = sec.SecItemCopyMatching
            sec_copy.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
            sec_copy.restype = ctypes.c_int32

            sec_add = sec.SecItemAdd
            sec_add.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
            sec_add.restype = ctypes.c_int32

            sec_del = sec.SecItemDelete
            sec_del.argtypes = [ctypes.c_void_p]
            sec_del.restype = ctypes.c_int32

            sec_access_create = sec.SecAccessCreate
            sec_access_create.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
            sec_access_create.restype = ctypes.c_int32

            sec_get_ui = getattr(sec, "SecKeychainGetUserInteractionAllowed", None)
            sec_set_ui = getattr(sec, "SecKeychainSetUserInteractionAllowed", None)
            if sec_get_ui is not None and sec_set_ui is not None:
                sec_get_ui.argtypes = [ctypes.POINTER(ctypes.c_bool)]
                sec_get_ui.restype = ctypes.c_int32
                sec_set_ui.argtypes = [ctypes.c_bool]
                sec_set_ui.restype = ctypes.c_int32
            else:
                sec_get_ui = None
                sec_set_ui = None

            def _sym(lib: Any, name: str) -> Any:
                return ctypes.c_void_p.in_dll(lib, name).value

            _SEC_FRAMEWORK_CTX = {
                "cf_str": cf_str,
                "cf_str_len": cf_str_len,
                "cf_str_get_cstr": cf_str_get_cstr,
                "cf_get_type_id": cf_get_type_id,
                "cf_str_type_id": cf_str_type_id,
                "cf_arr_type_id": cf_arr_type_id,
                "cf_arr_count": cf_arr_count,
                "cf_arr_val": cf_arr_val,
                "cf_data_create": cf_data_create,
                "cf_data_len": cf_data_len,
                "cf_data_ptr": cf_data_ptr,
                "cf_dict_new": cf_dict_new,
                "cf_dict_set": cf_dict_set,
                "cf_dict_get": cf_dict_get,
                "cf_release": cf_release,
                "sec_copy": sec_copy,
                "sec_add": sec_add,
                "sec_del": sec_del,
                "sec_access_create": sec_access_create,
                "sec_get_ui": sec_get_ui,
                "sec_set_ui": sec_set_ui,
                "kSecAttrAccess": _sym(sec, "kSecAttrAccess"),
                "key_cbs": ctypes.c_void_p.in_dll(cf, "kCFTypeDictionaryKeyCallBacks"),
                "val_cbs": ctypes.c_void_p.in_dll(cf, "kCFTypeDictionaryValueCallBacks"),
                "kCFBooleanTrue": _sym(cf, "kCFBooleanTrue"),
                "kSecClass": _sym(sec, "kSecClass"),
                "kSecClassGenericPassword": _sym(sec, "kSecClassGenericPassword"),
                "kSecAttrService": _sym(sec, "kSecAttrService"),
                "kSecAttrAccount": _sym(sec, "kSecAttrAccount"),
                "kSecValueData": _sym(sec, "kSecValueData"),
                "kSecReturnData": _sym(sec, "kSecReturnData"),
                "kSecReturnAttributes": _sym(sec, "kSecReturnAttributes"),
                "kSecMatchLimit": _sym(sec, "kSecMatchLimit"),
                "kSecMatchLimitOne": _sym(sec, "kSecMatchLimitOne"),
                "kSecMatchLimitAll": _sym(sec, "kSecMatchLimitAll"),
                "kSecMatchSearchList": _sym(sec, "kSecMatchSearchList"),
                "kSecUseAuthenticationUI": _sym(sec, "kSecUseAuthenticationUI"),
                "kSecUseAuthenticationUIFail": _sym(sec, "kSecUseAuthenticationUIFail"),
            }
            return _SEC_FRAMEWORK_CTX
        except Exception:
            return None


def _cfstring_to_py(ctx: Dict[str, Any], cf_val: Any) -> Optional[str]:
    if not cf_val:
        return None
    if int(ctx["cf_get_type_id"](cf_val)) != int(ctx["cf_str_type_id"]()):
        return None
    n_chars = int(ctx["cf_str_len"](cf_val))
    buf_size = max(64, n_chars * 4 + 1)
    buf = ctypes.create_string_buffer(buf_size)
    if not ctx["cf_str_get_cstr"](cf_val, buf, buf_size, 0x08000100):
        return None
    return buf.value.decode("utf-8", errors="strict")


def _sec_copy_matching_silent(ctx: Dict[str, Any], query: Any) -> Tuple[int, ctypes.c_void_p]:
    """Run SecItemCopyMatching with legacy macOS Keychain UI interaction strictly disabled.

    kSecUseAuthenticationUIFail alone is ignored by macOS for legacy file-based login.keychain-db items
    (per Apple SecItem.h), so we must also toggle SecKeychainSetUserInteractionAllowed(False).
    """
    sec_get_ui = ctx.get("sec_get_ui")
    sec_set_ui = ctx.get("sec_set_ui")
    if sec_get_ui is None or sec_set_ui is None:
        return _ERR_SEC_INTERACTION_NOT_ALLOWED, ctypes.c_void_p(0)
    out = ctypes.c_void_p(0)
    with _SEC_INTERACTION_LOCK:
        prev_ui = ctypes.c_bool(True)
        had_prev = int(sec_get_ui(ctypes.byref(prev_ui))) == _ERR_SEC_SUCCESS
        if int(sec_set_ui(False)) != _ERR_SEC_SUCCESS:
            return _ERR_SEC_INTERACTION_NOT_ALLOWED, ctypes.c_void_p(0)
        try:
            st = int(ctx["sec_copy"](query, ctypes.byref(out)))
        finally:
            try:
                sec_set_ui(bool(prev_ui.value) if had_prev else True)
            except Exception:
                pass
    return st, out


def _keychain_native_list_accounts(service: str, *, _search_list: Any = None) -> List[str]:
    """Silently list account names stored under ``service`` in macOS Keychain (attributes-only, zero prompts)."""
    ctx = _get_macos_security_ctx()
    if ctx is None or not service:
        return []
    refs: list[Any] = []
    try:
        q = ctx["cf_dict_new"](None, 0, ctypes.byref(ctx["key_cbs"]), ctypes.byref(ctx["val_cbs"]))
        if not q:
            return []
        refs.append(q)
        svc_cf = ctx["cf_str"](None, service.encode("utf-8"), 0x08000100)
        if not svc_cf:
            return []
        refs.append(svc_cf)
        ctx["cf_dict_set"](q, ctx["kSecClass"], ctx["kSecClassGenericPassword"])
        ctx["cf_dict_set"](q, ctx["kSecAttrService"], svc_cf)
        ctx["cf_dict_set"](q, ctx["kSecReturnAttributes"], ctx["kCFBooleanTrue"])
        ctx["cf_dict_set"](q, ctx["kSecMatchLimit"], ctx["kSecMatchLimitAll"])
        ctx["cf_dict_set"](q, ctx["kSecUseAuthenticationUI"], ctx["kSecUseAuthenticationUIFail"])
        if _search_list:
            ctx["cf_dict_set"](q, ctx["kSecMatchSearchList"], _search_list)
        st, out = _sec_copy_matching_silent(ctx, q)
        if st != _ERR_SEC_SUCCESS or not out.value:
            return []
        refs.append(out.value)
        accounts: List[str] = []
        if int(ctx["cf_get_type_id"](out.value)) == int(ctx["cf_arr_type_id"]()):
            count = int(ctx["cf_arr_count"](out.value))
            entries = [ctx["cf_arr_val"](out.value, i) for i in range(count)]
        else:
            entries = [out.value]
        for entry in entries:
            if not entry:
                continue
            acct_cf = ctx["cf_dict_get"](entry, ctx["kSecAttrAccount"])
            acct_str = _cfstring_to_py(ctx, acct_cf)
            if acct_str:
                raw_acct = acct_str.strip()
                if raw_acct and raw_acct not in accounts:
                    accounts.append(raw_acct)
        return accounts
    except Exception:
        return []
    finally:
        for ref in reversed(refs):
            try:
                ctx["cf_release"](ref)
            except Exception:
                pass


def _keychain_native_load(service: str, account: str, *, _search_list: Any = None) -> Optional[str]:
    """Strictly silent non-interactive Keychain lookup via SecItemCopyMatching (~2ms, never shows ACL prompt)."""
    ctx = _get_macos_security_ctx()
    if ctx is None or not service or not account:
        return None
    refs: list[Any] = []
    try:
        q = ctx["cf_dict_new"](None, 0, ctypes.byref(ctx["key_cbs"]), ctypes.byref(ctx["val_cbs"]))
        if not q:
            return None
        refs.append(q)
        svc_cf = ctx["cf_str"](None, service.encode("utf-8"), 0x08000100)
        acct_cf = ctx["cf_str"](None, account.encode("utf-8"), 0x08000100)
        if not svc_cf or not acct_cf:
            return None
        refs.extend([svc_cf, acct_cf])
        ctx["cf_dict_set"](q, ctx["kSecClass"], ctx["kSecClassGenericPassword"])
        ctx["cf_dict_set"](q, ctx["kSecAttrService"], svc_cf)
        ctx["cf_dict_set"](q, ctx["kSecAttrAccount"], acct_cf)
        ctx["cf_dict_set"](q, ctx["kSecReturnData"], ctx["kCFBooleanTrue"])
        ctx["cf_dict_set"](q, ctx["kSecMatchLimit"], ctx["kSecMatchLimitOne"])
        ctx["cf_dict_set"](q, ctx["kSecUseAuthenticationUI"], ctx["kSecUseAuthenticationUIFail"])
        if _search_list:
            ctx["cf_dict_set"](q, ctx["kSecMatchSearchList"], _search_list)
        st, out = _sec_copy_matching_silent(ctx, q)
        if st != _ERR_SEC_SUCCESS or not out.value:
            return None
        refs.append(out.value)
        n = int(ctx["cf_data_len"](out.value))
        if n <= 0:
            return None
        ptr = ctx["cf_data_ptr"](out.value)
        raw = bytes(ptr[:n]).decode("utf-8", errors="strict")
        return _decode_keychain_secret(raw)
    except Exception:
        return None
    finally:
        for ref in reversed(refs):
            try:
                ctx["cf_release"](ref)
            except Exception:
                pass


def _keychain_native_save(service: str, account: str, password: str) -> bool:
    """Save generic password via Security.framework SecItemAdd so signed Attendance.app owns the ACL."""
    ctx = _get_macos_security_ctx()
    if ctx is None or not service or not account or not password:
        return False
    refs: list[Any] = []
    try:
        svc_cf = ctx["cf_str"](None, service.encode("utf-8"), 0x08000100)
        acct_cf = ctx["cf_str"](None, account.encode("utf-8"), 0x08000100)
        encoded = _encode_keychain_secret(password).encode("utf-8")
        val_cf = ctx["cf_data_create"](None, encoded, len(encoded))
        if not svc_cf or not acct_cf or not val_cf:
            return False
        refs.extend([svc_cf, acct_cf, val_cf])

        dq = ctx["cf_dict_new"](None, 0, ctypes.byref(ctx["key_cbs"]), ctypes.byref(ctx["val_cbs"]))
        if dq:
            refs.append(dq)
            ctx["cf_dict_set"](dq, ctx["kSecClass"], ctx["kSecClassGenericPassword"])
            ctx["cf_dict_set"](dq, ctx["kSecAttrService"], svc_cf)
            ctx["cf_dict_set"](dq, ctx["kSecAttrAccount"], acct_cf)
            ctx["sec_del"](dq)

        aq = ctx["cf_dict_new"](None, 0, ctypes.byref(ctx["key_cbs"]), ctypes.byref(ctx["val_cbs"]))
        if not aq:
            return False
        refs.append(aq)
        ctx["cf_dict_set"](aq, ctx["kSecClass"], ctx["kSecClassGenericPassword"])
        ctx["cf_dict_set"](aq, ctx["kSecAttrService"], svc_cf)
        ctx["cf_dict_set"](aq, ctx["kSecAttrAccount"], acct_cf)
        ctx["cf_dict_set"](aq, ctx["kSecValueData"], val_cf)
        # Attach a default SecAccessRef for the creating app (note: NULL trustedlist means calling app only).
        access = ctypes.c_void_p(0)
        desc_cf = ctx["cf_str"](None, b"XMUM Attendance", 0x08000100)
        if desc_cf:
            refs.append(desc_cf)
            if int(ctx["sec_access_create"](desc_cf, None, ctypes.byref(access))) == _ERR_SEC_SUCCESS and access.value:
                refs.append(access.value)
                ctx["cf_dict_set"](aq, ctx["kSecAttrAccess"], access.value)
        st = int(ctx["sec_add"](aq, None))
        if st != _ERR_SEC_SUCCESS:
            return False
        return _keychain_native_load(service, account) == password
    except Exception:
        return False
    finally:
        for ref in reversed(refs):
            try:
                ctx["cf_release"](ref)
            except Exception:
                pass


# ---- macOS machine-bound file secret store (no Keychain => no password prompts) ----
_SECRET_STORE_LOCK = threading.RLock()
_MACHINE_KEY_CACHE: Optional[bytes] = None


def _file_secrets_enabled() -> bool:
    return sys.platform == "darwin" and (bool(getattr(sys, "frozen", False)) or os.environ.get("XMUM_FILE_SECRETS") == "1")


def _secret_store_path() -> Path:
    override = os.environ.get("XMUM_SECRET_STORE_PATH")
    if override:
        return Path(override)
    return Path.home() / ".xmum-attendance-secrets.json"


def _macos_platform_uuid() -> str:
    """Read macOS IOPlatformUUID via IOKit (zero PATH/subprocess dependency), with /usr/sbin/ioreg fallback."""
    if sys.platform != "darwin":
        return ""
    try:
        iokit = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/IOKit.framework/IOKit")
        cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        io_matching = iokit.IOServiceMatching
        io_matching.argtypes = [ctypes.c_char_p]
        io_matching.restype = ctypes.c_void_p
        io_get_svc = iokit.IOServiceGetMatchingService
        io_get_svc.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        io_get_svc.restype = ctypes.c_uint32
        io_create_prop = iokit.IORegistryEntryCreateCFProperty
        io_create_prop.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
        io_create_prop.restype = ctypes.c_void_p
        io_release = iokit.IOObjectRelease
        io_release.argtypes = [ctypes.c_uint32]

        cf_str = cf.CFStringCreateWithCString
        cf_str.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf_str.restype = ctypes.c_void_p
        cf_get_cstr = cf.CFStringGetCString
        cf_get_cstr.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf_get_cstr.restype = ctypes.c_bool
        cf_release = cf.CFRelease
        cf_release.argtypes = [ctypes.c_void_p]

        matching = io_matching(b"IOPlatformExpertDevice")
        svc = int(io_get_svc(0, matching)) if matching else 0
        if svc:
            key_cf = None
            prop_cf = None
            try:
                key_cf = cf_str(None, b"IOPlatformUUID", 0x08000100)
                if key_cf:
                    prop_cf = io_create_prop(svc, key_cf, None, 0)
                    if prop_cf:
                        buf = ctypes.create_string_buffer(128)
                        if cf_get_cstr(prop_cf, buf, 128, 0x08000100):
                            val = buf.value.decode("utf-8", errors="strict").strip()
                            if val:
                                return val
            finally:
                if prop_cf:
                    cf_release(prop_cf)
                if key_cf:
                    cf_release(key_cf)
                io_release(svc)
    except Exception:
        pass
    for ioreg_bin in ("/usr/sbin/ioreg", "ioreg"):
        try:
            rc, out, _ = run_cmd([ioreg_bin, "-rd1", "-c", "IOPlatformExpertDevice"], timeout=5)
            m = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', out or "")
            if rc == 0 and m:
                return m.group(1).strip()
        except Exception:
            continue
    return ""


def _machine_key() -> bytes:
    """32-byte key bound to this Mac (IOPlatformUUID) + user; never leaves the device."""
    global _MACHINE_KEY_CACHE
    with _SECRET_STORE_LOCK:
        if _MACHINE_KEY_CACHE is not None:
            return _MACHINE_KEY_CACHE
    import hashlib

    hw = _macos_platform_uuid()
    seed = f"xmum-attendance|v1|{hw}|{os.getuid() if hasattr(os, 'getuid') else ''}|{Path.home()}"
    derived = hashlib.pbkdf2_hmac("sha256", seed.encode("utf-8"), b"xmum-attendance-secret-store", 120_000, 32)
    if hw or sys.platform != "darwin":
        with _SECRET_STORE_LOCK:
            _MACHINE_KEY_CACHE = derived
    return derived


def _stream_xor(key: bytes, nonce: bytes, data: bytes) -> bytes:
    import hashlib
    import hmac

    out = bytearray()
    counter = 0
    while len(out) < len(data):
        out += hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(a ^ b for a, b in zip(data, out))


def _seal_secret(plaintext: str) -> str:
    import hashlib
    import hmac

    key = _machine_key()
    nonce = os.urandom(16)
    ct = _stream_xor(key, nonce, plaintext.encode("utf-8"))
    tag = hmac.new(key, b"mac" + nonce + ct, hashlib.sha256).digest()
    return base64.b64encode(nonce + ct + tag).decode("ascii")


def _open_secret(token: str) -> Optional[str]:
    import hashlib
    import hmac

    try:
        raw = base64.b64decode(token.encode("ascii"))
        nonce, ct, tag = raw[:16], raw[16:-32], raw[-32:]
        key = _machine_key()
        if not hmac.compare_digest(tag, hmac.new(key, b"mac" + nonce + ct, hashlib.sha256).digest()):
            return None
        return _stream_xor(key, nonce, ct).decode("utf-8")
    except Exception:
        return None


def _read_secret_store() -> Dict[str, Any]:
    path = _secret_store_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            items = data.get("items")
            return {"migrated": bool(data.get("migrated")), "items": dict(items) if isinstance(items, dict) else {}}
    except Exception:
        pass
    return {"migrated": False, "items": {}}


def _write_secret_store(store: Dict[str, Any]) -> None:
    atomic_write_json(_secret_store_path(), store, platform="darwin")


def _file_secret_get(service: str, account: str) -> Optional[str]:
    with _SECRET_STORE_LOCK:
        token = _read_secret_store()["items"].get(f"{service}|{account}")
    return _open_secret(token) if token else None


def _file_secret_any(service: str) -> Tuple[str, str]:
    with _SECRET_STORE_LOCK:
        items = _read_secret_store()["items"]
    for k, token in items.items():
        svc, _, acct = k.partition("|")
        if svc == service:
            pw = _open_secret(token)
            if pw:
                return acct, pw
    return "", ""


def _file_secret_set(service: str, account: str, password: str, *, mark_migrated: bool = True) -> bool:
    try:
        with _SECRET_STORE_LOCK:
            store = _read_secret_store()
            store["items"][f"{service}|{account}"] = _seal_secret(password)
            if mark_migrated:
                store["migrated"] = True
                _LEGACY_MIGRATION_DONE.add((str(_secret_store_path()), service))
            _write_secret_store(store)
        return _file_secret_get(service, account) == password
    except Exception:
        return False


def _file_secret_delete(service: str, account: Optional[str]) -> None:
    try:
        with _SECRET_STORE_LOCK:
            store = _read_secret_store()
            if account:
                store["items"].pop(f"{service}|{account}", None)
            else:
                store["items"] = {k: v for k, v in store["items"].items() if not k.startswith(f"{service}|")}
            store["migrated"] = True  # never resurrect deleted secrets from the legacy Keychain
            _LEGACY_MIGRATION_DONE.add((str(_secret_store_path()), service))
            _write_secret_store(store)
    except Exception:
        pass


def _file_secret_mark_migrated(service: str = KEYCHAIN_SERVICE) -> None:
    try:
        with _SECRET_STORE_LOCK:
            store = _read_secret_store()
            _LEGACY_MIGRATION_DONE.add((str(_secret_store_path()), service))
            if not store["migrated"]:
                store["migrated"] = True
                _write_secret_store(store)
    except Exception:
        pass


def clear_keychain_mem_cache() -> None:
    """Clear the in-process macOS Keychain read cache."""
    with _KEYCHAIN_CACHE_LOCK:
        _KEYCHAIN_MEM_CACHE.clear()
        _KEYCHAIN_ANY_CACHE.clear()
    with _SECRET_STORE_LOCK:
        _LEGACY_MIGRATION_DONE.clear()


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_protect(plaintext: str) -> str:
    raw = plaintext.encode("utf-8")
    blob_in = _DataBlob(len(raw), ctypes.create_string_buffer(raw, len(raw)))
    blob_out = _DataBlob()
    if not ctypes.windll.crypt32.CryptProtectData(  # type: ignore[attr-defined]
        ctypes.byref(blob_in), "XMUM-Attendance", None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise RuntimeError("Windows DPAPI CryptProtectData failed")
    try:
        protected = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return base64.b64encode(protected).decode("ascii")
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)  # type: ignore[attr-defined]


def _dpapi_unprotect(b64_cipher: str) -> str:
    raw = base64.b64decode(b64_cipher.encode("ascii"))
    blob_in = _DataBlob(len(raw), ctypes.create_string_buffer(raw, len(raw)))
    blob_out = _DataBlob()
    if not ctypes.windll.crypt32.CryptUnprotectData(  # type: ignore[attr-defined]
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise RuntimeError("Windows DPAPI CryptUnprotectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData).decode("utf-8")
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)  # type: ignore[attr-defined]


def default_windows_cred_path() -> Path:
    return app_data_path("credentials.json", ".xmum-attendance.env", platform="win32")


def default_posix_cred_path() -> Path:
    return Path.home() / ".xmum-attendance.env"


def default_accounts_path(platform: Optional[str] = None) -> Path:
    return app_data_path("accounts.json", ".xmum-attendance-accounts.json", platform=platform)


def _resolve_accounts_path(
    *,
    accounts_path: Optional[Path] = None,
    posix_path: Optional[Path] = None,
    platform: Optional[str] = None,
) -> Path:
    if accounts_path is not None:
        return accounts_path
    if posix_path is not None:
        return posix_path.parent / ".xmum-attendance-accounts.json"
    return default_accounts_path(platform=platform)


def _load_account_index(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {"active": "", "accounts": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            active = str(raw.get("active") or "").strip().upper()
            seen: list[str] = []
            for item in raw.get("accounts") or []:
                u = str(item or "").strip().upper()
                if u and u not in seen:
                    seen.append(u)
            if active and active not in seen:
                seen.insert(0, active)
            return {"active": active, "accounts": seen}
    except Exception:
        pass
    return {"active": "", "accounts": []}


def _save_account_index(path: Path, active: str, accounts: list[str], *, platform: Optional[str] = None) -> None:
    clean_active = str(active or "").strip().upper()
    seen: list[str] = []
    for item in accounts:
        u = str(item or "").strip().upper()
        if u and u not in seen:
            seen.append(u)
    if clean_active and clean_active not in seen:
        seen.insert(0, clean_active)
    if not seen and not clean_active:
        try:
            if path.exists():
                path.unlink()
        except Exception:
            pass
        return
    atomic_write_json(path, {"active": clean_active, "accounts": seen}, platform=platform)


def _parse_env_file(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip()
            if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
                try:
                    v = json.loads(v) if v.startswith('"') else v[1:-1]
                except Exception:
                    v = v[1:-1]
            out[k] = v
    except Exception:
        pass
    return out


def _default_security_run(args: list[str], stdin_text: Optional[str] = None) -> tuple[int, str, str]:
    return run_cmd(["security", *args], timeout=8, stdin_text=stdin_text)


def _encode_keychain_secret(password: str) -> str:
    b64 = base64.b64encode(password.encode("utf-8")).decode("ascii")
    return f"{_KEYCHAIN_B64_PREFIX}{b64}"


def _decode_keychain_secret(raw: str) -> str:
    val = str(raw or "").rstrip("\r\n")
    if val.startswith(_KEYCHAIN_B64_PREFIX):
        payload = val[len(_KEYCHAIN_B64_PREFIX) :]
        return base64.b64decode(payload.encode("ascii")).decode("utf-8")
    return val


def _keychain_delete(
    service: str = KEYCHAIN_SERVICE,
    account: Optional[str] = None,
    run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> None:
    runner = run_fn or _default_security_run
    use_mem = run_fn is None or run_fn is _default_security_run
    clean_acct = str(account or "").strip().upper()
    if run_fn is None and _file_secrets_enabled():
        _file_secret_delete(service, clean_acct or None)
        with _KEYCHAIN_CACHE_LOCK:
            if clean_acct:
                _KEYCHAIN_MEM_CACHE.pop((service, clean_acct), None)
                hit = _KEYCHAIN_ANY_CACHE.get(service)
                if hit and hit[0] == clean_acct:
                    _KEYCHAIN_ANY_CACHE.pop(service, None)
            else:
                for k in [key for key in _KEYCHAIN_MEM_CACHE if key[0] == service]:
                    _KEYCHAIN_MEM_CACHE.pop(k, None)
                _KEYCHAIN_ANY_CACHE.pop(service, None)
        return
    if use_mem:
        with _KEYCHAIN_CACHE_LOCK:
            if clean_acct:
                _KEYCHAIN_MEM_CACHE.pop((service, clean_acct), None)
                any_hit = _KEYCHAIN_ANY_CACHE.get(service)
                if any_hit and any_hit[0] == clean_acct:
                    _KEYCHAIN_ANY_CACHE.pop(service, None)
            else:
                for k in [key for key in _KEYCHAIN_MEM_CACHE if key[0] == service]:
                    _KEYCHAIN_MEM_CACHE.pop(k, None)
                _KEYCHAIN_ANY_CACHE.pop(service, None)
    base_cmd = ["delete-generic-password", "-s", service]
    if clean_acct:
        base_cmd.extend(["-a", clean_acct])
    for _ in range(5):
        rc, _, _ = runner(base_cmd, None)
        if rc != 0:
            break


def _keychain_save(
    username: str,
    password: str,
    service: str = KEYCHAIN_SERVICE,
    run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> bool:
    runner = run_fn or _default_security_run
    use_mem = run_fn is None or run_fn is _default_security_run
    clean_u = str(username or "").strip().upper()
    if run_fn is None and _file_secrets_enabled():
        if _file_secret_set(service, clean_u, password):
            with _KEYCHAIN_CACHE_LOCK:
                _KEYCHAIN_MEM_CACHE[(service, clean_u)] = (clean_u, password)
                _KEYCHAIN_ANY_CACHE[service] = (clean_u, password)
            return True
        return False
    if sys.platform == "darwin" and run_fn is None and getattr(sys, "frozen", False):
        if _keychain_native_save(service, clean_u, password):
            with _KEYCHAIN_CACHE_LOCK:
                _KEYCHAIN_MEM_CACHE[(service, clean_u)] = (clean_u, password)
                _KEYCHAIN_ANY_CACHE[service] = (clean_u, password)
            return True
    _keychain_delete(service=service, account=clean_u, run_fn=runner)
    encoded = _encode_keychain_secret(password)
    hex_secret = encoded.encode("utf-8").hex()
    stdin_cmd = f"add-generic-password -U -a {json.dumps(clean_u)} -s {json.dumps(service)} -X {hex_secret}\n"
    rc, _, _ = runner(["-i"], stdin_cmd)
    if rc != 0:
        return False
    # `security -i` returns 0 even if an inner command fails; verify round-trip before returning True.
    ku, kp = _keychain_load(service=service, account=clean_u, run_fn=runner, bypass_cache=True)
    ok = ku == clean_u and kp == password
    if ok and use_mem:
        with _KEYCHAIN_CACHE_LOCK:
            _KEYCHAIN_MEM_CACHE[(service, clean_u)] = (clean_u, password)
            _KEYCHAIN_ANY_CACHE[service] = (clean_u, password)
    return ok


def _migrate_legacy_keychain_once(service: str, account: str = "") -> Dict[str, Any]:
    """Silently migrate readable pre-1.9.30 Keychain items once; never triggers a macOS password prompt."""
    store_key = (str(_secret_store_path()), service)
    with _SECRET_STORE_LOCK:
        store = _read_secret_store()
        if store["migrated"] or store_key in _LEGACY_MIGRATION_DONE:
            return store
        items = dict(store["items"])
        candidates: List[str] = []
        for acct in _keychain_native_list_accounts(service):
            raw_acct = str(acct or "").strip()
            if raw_acct and raw_acct not in candidates:
                candidates.append(raw_acct)
        clean_req = str(account or "").strip().upper()
        if clean_req and not any(c.upper() == clean_req for c in candidates):
            candidates.append(clean_req)
        for raw_acct in candidates:
            clean_acct = raw_acct.upper()
            item_key = f"{service}|{clean_acct}"
            existing = items.get(item_key)
            if existing and _open_secret(existing):
                continue
            pw = _keychain_native_load(service, raw_acct)
            if pw:
                items[item_key] = _seal_secret(pw)
        store = {"migrated": True, "items": items}
        _LEGACY_MIGRATION_DONE.add(store_key)
        try:
            _write_secret_store(store)
        except Exception:
            pass
        return store


def _keychain_load(
    service: str = KEYCHAIN_SERVICE,
    account: Optional[str] = None,
    run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
    *,
    bypass_cache: bool = False,
) -> Tuple[str, str]:
    runner = run_fn or _default_security_run
    use_mem = (not bypass_cache) and (run_fn is None or run_fn is _default_security_run)
    raw_acct = str(account or "").strip()
    lookup_acct = raw_acct.upper() if raw_acct else ""
    if use_mem:
        with _KEYCHAIN_CACHE_LOCK:
            if lookup_acct:
                hit = _KEYCHAIN_MEM_CACHE.get((service, lookup_acct))
                if hit is not None:
                    return hit
            else:
                hit = _KEYCHAIN_ANY_CACHE.get(service)
                if hit is not None:
                    return hit
    file_mode = run_fn is None and _file_secrets_enabled()
    if file_mode:
        store = _migrate_legacy_keychain_once(service, lookup_acct)
        items = store["items"]
        if lookup_acct:
            token = items.get(f"{service}|{lookup_acct}")
            pw = _open_secret(token) if token else None
            if pw:
                with _KEYCHAIN_CACHE_LOCK:
                    _KEYCHAIN_MEM_CACHE[(service, lookup_acct)] = (lookup_acct, pw)
                    _KEYCHAIN_ANY_CACHE.setdefault(service, (lookup_acct, pw))
                return lookup_acct, pw
            return "", ""
        for k, token in items.items():
            svc, _, acct = k.partition("|")
            if svc == service and acct:
                pw = _open_secret(token)
                if pw:
                    with _KEYCHAIN_CACHE_LOCK:
                        _KEYCHAIN_MEM_CACHE[(service, acct)] = (acct, pw)
                        _KEYCHAIN_ANY_CACHE.setdefault(service, (acct, pw))
                    return acct, pw
        return "", ""
    if not lookup_acct:
        rc_meta, meta_out, _ = runner(["find-generic-password", "-s", service], None)
        if rc_meta != 0:
            return "", ""
        m = _ACCT_RE.search(meta_out or "")
        if not m:
            return "", ""
        raw_acct = m.group(1).strip()
        lookup_acct = raw_acct
    clean_acct = raw_acct.upper()
    if sys.platform == "darwin" and run_fn is None and lookup_acct:
        native_pw = _keychain_native_load(service, lookup_acct)
        if native_pw:
            if use_mem:
                with _KEYCHAIN_CACHE_LOCK:
                    _KEYCHAIN_MEM_CACHE[(service, clean_acct)] = (clean_acct, native_pw)
                    _KEYCHAIN_ANY_CACHE.setdefault(service, (clean_acct, native_pw))
            return clean_acct, native_pw
    rc_pw, pw_out, _ = runner(["find-generic-password", "-s", service, "-a", lookup_acct, "-w"], None)
    if rc_pw != 0:
        return "", ""
    try:
        password = _decode_keychain_secret(pw_out)
    except Exception:
        return "", ""
    if clean_acct and password:
        if sys.platform == "darwin" and run_fn is None and getattr(sys, "frozen", False):
            # One-time migration: re-store with an open ACL so future launches never prompt.
            try:
                _keychain_native_save(service, clean_acct, password)
            except Exception:
                pass
        if use_mem:
            with _KEYCHAIN_CACHE_LOCK:
                _KEYCHAIN_MEM_CACHE[(service, clean_acct)] = (clean_acct, password)
                _KEYCHAIN_ANY_CACHE.setdefault(service, (clean_acct, password))
        return clean_acct, password
    return "", ""


def _read_windows_store(w_target: Path) -> tuple[str, Dict[str, str]]:
    """Return (active_user, {user: plaintext_password}) from Windows DPAPI JSON."""
    if not w_target.is_file():
        return "", {}
    try:
        data = json.loads(w_target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return "", {}
        accounts: Dict[str, str] = {}
        raw_map = data.get("accounts")
        if isinstance(raw_map, dict):
            for k, v in raw_map.items():
                u = str(k or "").strip().upper()
                if u and v:
                    try:
                        pw = _dpapi_unprotect(str(v))
                        if pw:
                            accounts[u] = pw
                    except Exception:
                        pass
        legacy_u = str(data.get("username") or "").strip().upper()
        legacy_dp = str(data.get("password_dpapi") or "")
        if legacy_u and legacy_dp and legacy_u not in accounts:
            try:
                pw = _dpapi_unprotect(legacy_dp)
                if pw:
                    accounts[legacy_u] = pw
            except Exception:
                pass
        active = str(data.get("active") or legacy_u or "").strip().upper()
        if active not in accounts:
            active = next(iter(accounts), "")
        return active, accounts
    except Exception:
        return "", {}


def _write_windows_store(
    w_target: Path,
    active: str,
    accounts: Dict[str, str],
    *,
    wifi_accounts_enc: Optional[Dict[str, str]] = None,
) -> Path:
    clean_accounts = {str(k).strip().upper(): str(v) for k, v in accounts.items() if str(k).strip() and v}
    if not clean_accounts:
        if w_target.exists():
            w_target.unlink()
        return w_target
    active_u = str(active or "").strip().upper()
    if active_u not in clean_accounts:
        active_u = next(iter(clean_accounts))
    preserved_wifi: Dict[str, str] = {}
    if wifi_accounts_enc is not None:
        preserved_wifi = {
            str(k).strip().upper(): str(v)
            for k, v in wifi_accounts_enc.items()
            if str(k).strip().upper() in clean_accounts and v
        }
    elif w_target.is_file():
        try:
            raw_prev = json.loads(w_target.read_text(encoding="utf-8"))
            if isinstance(raw_prev, dict) and isinstance(raw_prev.get("wifi_accounts"), dict):
                preserved_wifi = {
                    str(k).strip().upper(): str(v)
                    for k, v in raw_prev["wifi_accounts"].items()
                    if str(k).strip().upper() in clean_accounts and v
                }
        except Exception:
            preserved_wifi = {}
    enc_map = {u: _dpapi_protect(pw) for u, pw in clean_accounts.items()}
    payload: Dict[str, Any] = {
        "active": active_u,
        "accounts": enc_map,
        "username": active_u,
        "password_dpapi": enc_map[active_u],
    }
    if preserved_wifi:
        payload["wifi_accounts"] = preserved_wifi
    return atomic_write_json(w_target, payload, platform="win32")


def _read_posix_wifi_map(p_target: Path) -> Dict[str, str]:
    parsed = _parse_env_file(p_target)
    out: Dict[str, str] = {}
    raw_multi = parsed.get("XMUM_WIFI_PASSWORDS_JSON")
    if raw_multi:
        try:
            loaded = json.loads(raw_multi)
            if isinstance(loaded, dict):
                for k, v in loaded.items():
                    u = str(k or "").strip().upper()
                    pw = str(v or "")
                    if u and pw:
                        out[u] = pw
        except Exception:
            pass
    return out


def _read_posix_store(p_target: Path) -> tuple[str, Dict[str, str]]:
    parsed = _parse_env_file(p_target)
    accounts: Dict[str, str] = {}
    raw_multi = parsed.get("XMUM_ACCOUNTS_JSON")
    if raw_multi:
        try:
            loaded = json.loads(raw_multi)
            if isinstance(loaded, dict):
                for k, v in loaded.items():
                    u = str(k or "").strip().upper()
                    pw = str(v or "")
                    if u and pw:
                        accounts[u] = pw
        except Exception:
            pass
    active_u = str(parsed.get("XMUM_USERNAME") or "").strip().upper()
    active_p = str(parsed.get("XMUM_CAS_PASSWORD") or parsed.get("XMUM_PASSWORD") or "").strip("\r\n")
    if active_u and active_p:
        accounts[active_u] = active_p
    if active_u not in accounts:
        active_u = next(iter(accounts), "")
    return active_u, accounts


def _write_posix_store(
    p_target: Path,
    active: str,
    accounts: Dict[str, str],
    *,
    wifi_accounts: Optional[Dict[str, str]] = None,
) -> Path:
    clean_accounts = {str(k).strip().upper(): str(v) for k, v in accounts.items() if str(k).strip() and v}
    if not clean_accounts:
        if p_target.exists():
            p_target.unlink()
        return p_target
    active_u = str(active or "").strip().upper()
    if active_u not in clean_accounts:
        active_u = next(iter(clean_accounts))
    preserved_wifi = (
        {
            str(k).strip().upper(): str(v)
            for k, v in wifi_accounts.items()
            if str(k).strip().upper() in clean_accounts and v
        }
        if wifi_accounts is not None
        else {u: pw for u, pw in _read_posix_wifi_map(p_target).items() if u in clean_accounts}
    )
    p_target.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Local XMUM Attendance credentials (stored locally, chmod 600)",
        f"XMUM_USERNAME={active_u}",
        f"XMUM_CAS_PASSWORD={json.dumps(clean_accounts[active_u])}",
    ]
    if len(clean_accounts) > 1:
        lines.append(f"XMUM_ACCOUNTS_JSON={json.dumps(json.dumps(clean_accounts))}")
    if preserved_wifi:
        lines.append(f"XMUM_WIFI_PASSWORDS_JSON={json.dumps(json.dumps(preserved_wifi))}")
    payload = "\n".join(lines) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{p_target.name}.", dir=str(p_target.parent))
    try:
        try:
            os.chmod(tmp_name, 0o600)
        except Exception:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, p_target)
        try:
            os.chmod(p_target, 0o600)
        except Exception:
            pass
    except Exception:
        try:
            os.unlink(tmp_name)
        except Exception:
            pass
        raise
    return p_target


def save_credentials(
    username: str,
    password: str,
    *,
    platform: Optional[str] = None,
    win_path: Optional[Path] = None,
    posix_path: Optional[Path] = None,
    accounts_path: Optional[Path] = None,
    use_keychain: Optional[bool] = None,
    security_run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> Path:
    plat = platform or sys.platform
    clean_u = str(username or "").strip().upper()
    clean_p = str(password or "").replace("\r", "").replace("\n", "")
    if not clean_u or not clean_p:
        raise ValueError("Student ID and password are required")

    if plat == "win32":
        target = win_path or default_windows_cred_path()
        _, accounts = _read_windows_store(target)
        accounts[clean_u] = clean_p
        if win_path is None and posix_path is None:
            clear_portal_session(clean_u, platform=plat)
        return _write_windows_store(target, clean_u, accounts)

    if win_path is None and posix_path is None:
        clear_portal_session(clean_u, platform=plat)

    should_use_kc = (posix_path is None) if use_keychain is None else bool(use_keychain)
    if plat == "darwin" and should_use_kc:
        try:
            if _keychain_save(clean_u, clean_p, run_fn=security_run_fn):
                idx_path = _resolve_accounts_path(accounts_path=accounts_path, posix_path=posix_path, platform=plat)
                idx = _load_account_index(idx_path)
                accts = idx["accounts"]
                if clean_u not in accts:
                    accts.append(clean_u)
                legacy = posix_path or default_posix_cred_path()
                unmigrated: Dict[str, str] = {}
                legacy_active = ""
                if legacy.is_file():
                    legacy_accts: Dict[str, str] = {}
                    try:
                        legacy_active, legacy_accts = _read_posix_store(legacy)
                        for lu, lp in legacy_accts.items():
                            if lu == clean_u:
                                continue
                            try:
                                existing_u, existing_p = _keychain_load(account=lu, run_fn=security_run_fn)
                                if (existing_u and existing_p) or _keychain_save(lu, lp, run_fn=security_run_fn):
                                    if lu not in accts:
                                        accts.append(lu)
                                else:
                                    unmigrated[lu] = lp
                                    if lu not in accts:
                                        accts.append(lu)
                            except Exception:
                                unmigrated[lu] = lp
                                if lu not in accts:
                                    accts.append(lu)
                    except Exception:
                        unmigrated = {"__keep__": "1"}
                _save_account_index(idx_path, clean_u, accts, platform=plat)
                if not unmigrated:
                    try:
                        if legacy.is_file():
                            legacy.unlink()
                    except Exception:
                        pass
                elif "__keep__" not in unmigrated:
                    try:
                        _write_posix_store(legacy, legacy_active or next(iter(unmigrated)), unmigrated)
                    except Exception:
                        pass
                return Path(f"keychain://{KEYCHAIN_SERVICE}")
        except Exception:
            pass

    target = posix_path or default_posix_cred_path()
    _, accounts = _read_posix_store(target)
    accounts[clean_u] = clean_p
    saved_path = _write_posix_store(target, clean_u, accounts)
    if plat == "darwin" and should_use_kc:
        try:
            idx_path = _resolve_accounts_path(accounts_path=accounts_path, posix_path=posix_path, platform=plat)
            idx = _load_account_index(idx_path)
            accts = idx["accounts"]
            if clean_u not in accts:
                accts.append(clean_u)
            _save_account_index(idx_path, clean_u, accts, platform=plat)
        except Exception:
            pass
    return saved_path


def load_credentials(
    *,
    env: Optional[Dict[str, str]] = None,
    platform: Optional[str] = None,
    win_path: Optional[Path] = None,
    posix_path: Optional[Path] = None,
    accounts_path: Optional[Path] = None,
    use_keychain: Optional[bool] = None,
    security_run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> Tuple[str, str]:
    env_map = env if env is not None else os.environ
    env_u = str(env_map.get("XMUM_USERNAME") or "").strip().upper()
    env_p = str(env_map.get("XMUM_CAS_PASSWORD") or env_map.get("XMUM_PASSWORD") or "").strip("\r\n")
    if env_u and env_p:
        return env_u, env_p

    plat = platform or sys.platform
    if plat == "win32":
        w_target = win_path or default_windows_cred_path()
        active_u, accounts = _read_windows_store(w_target)
        if active_u and active_u in accounts:
            return active_u, accounts[active_u]

    should_use_kc = (posix_path is None) if use_keychain is None else bool(use_keychain)
    p_target = posix_path or default_posix_cred_path()
    posix_active, posix_accounts = _read_posix_store(p_target)

    if plat == "darwin" and should_use_kc:
        idx_path = _resolve_accounts_path(accounts_path=accounts_path, posix_path=posix_path, platform=plat)
        idx = _load_account_index(idx_path)
        candidates: list[str] = []
        for cand in (
            ([idx["active"]] if idx["active"] else [])
            + list(idx["accounts"])
            + ([posix_active] if posix_active else [])
            + list(posix_accounts.keys())
        ):
            if cand and cand not in candidates:
                candidates.append(cand)
        for acct in candidates:
            try:
                ku, kp = _keychain_load(account=acct, run_fn=security_run_fn)
                if ku and kp:
                    # Prefer already-stored Keychain password over any stale legacy .env copy
                    if acct in posix_accounts:
                        remaining_posix = {u: p for u, p in posix_accounts.items() if u != acct}
                        try:
                            if not remaining_posix:
                                if p_target.is_file():
                                    p_target.unlink()
                            else:
                                _write_posix_store(p_target, next(iter(remaining_posix)), remaining_posix)
                        except Exception:
                            pass
                    return ku, kp
            except Exception:
                pass
            if acct in posix_accounts:
                pw = posix_accounts[acct]
                try:
                    if _keychain_save(acct, pw, run_fn=security_run_fn):
                        remaining_posix = {u: p for u, p in posix_accounts.items() if u != acct}
                        for u_other in list(remaining_posix.keys()):
                            try:
                                ex_u, ex_p = _keychain_load(account=u_other, run_fn=security_run_fn)
                                if (ex_u and ex_p) or _keychain_save(u_other, remaining_posix[u_other], run_fn=security_run_fn):
                                    del remaining_posix[u_other]
                            except Exception:
                                pass
                        merged = idx["accounts"] + [u_item for u_item in posix_accounts if u_item not in idx["accounts"]]
                        _save_account_index(idx_path, idx["active"] or acct, merged, platform=plat)
                        if not remaining_posix:
                            try:
                                if p_target.is_file():
                                    p_target.unlink()
                            except Exception:
                                pass
                        else:
                            try:
                                _write_posix_store(p_target, next(iter(remaining_posix)), remaining_posix)
                            except Exception:
                                pass
                except Exception:
                    pass
                return acct, pw
        try:
            ku, kp = _keychain_load(run_fn=security_run_fn)
            if ku and kp:
                accts = list(idx["accounts"])
                if ku not in accts:
                    accts.append(ku)
                _save_account_index(idx_path, ku, accts, platform=plat)
                return ku, kp
        except Exception:
            pass

    if posix_active and posix_active in posix_accounts:
        return posix_active, posix_accounts[posix_active]

    return "", ""


def list_saved_accounts(
    *,
    platform: Optional[str] = None,
    win_path: Optional[Path] = None,
    posix_path: Optional[Path] = None,
    accounts_path: Optional[Path] = None,
    use_keychain: Optional[bool] = None,
    security_run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> list[str]:
    """Return list of saved Student IDs (active account first when known)."""
    plat = platform or sys.platform
    if plat == "win32":
        active_u, accounts = _read_windows_store(win_path or default_windows_cred_path())
        ordered = ([active_u] if active_u in accounts else []) + [u for u in accounts if u != active_u]
        return ordered

    p_target = posix_path or default_posix_cred_path()
    posix_active, posix_accounts = _read_posix_store(p_target)
    should_use_kc = (posix_path is None) if use_keychain is None else bool(use_keychain)
    if plat == "darwin" and should_use_kc:
        idx_path = _resolve_accounts_path(accounts_path=accounts_path, posix_path=posix_path, platform=plat)
        idx = _load_account_index(idx_path)
        valid: list[str] = []
        candidates: list[str] = []
        for cand in (
            ([idx["active"]] if idx["active"] else [])
            + list(idx["accounts"])
            + ([posix_active] if posix_active else [])
            + list(posix_accounts.keys())
        ):
            if cand and cand not in candidates:
                candidates.append(cand)
        for acct in candidates:
            if acct in posix_accounts:
                if acct not in valid:
                    valid.append(acct)
                continue
            try:
                ku, kp = _keychain_load(account=acct, run_fn=security_run_fn)
                if ku and kp and ku not in valid:
                    valid.append(ku)
            except Exception:
                pass
        if not valid:
            try:
                ku, kp = _keychain_load(run_fn=security_run_fn)
                if ku and kp:
                    valid.append(ku)
                    _save_account_index(idx_path, ku, valid, platform=plat)
            except Exception:
                pass
        return valid

    return ([posix_active] if posix_active in posix_accounts else []) + [u for u in posix_accounts if u != posix_active]


def switch_saved_account(
    username: str,
    *,
    platform: Optional[str] = None,
    win_path: Optional[Path] = None,
    posix_path: Optional[Path] = None,
    accounts_path: Optional[Path] = None,
    use_keychain: Optional[bool] = None,
    security_run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> Tuple[str, str]:
    """Make an already-saved Student ID the active account without deleting others."""
    clean_u = str(username or "").strip().upper()
    if not clean_u:
        return "", ""
    plat = platform or sys.platform

    if plat == "win32":
        w_target = win_path or default_windows_cred_path()
        _, accounts = _read_windows_store(w_target)
        if clean_u in accounts:
            _write_windows_store(w_target, clean_u, accounts)
            return clean_u, accounts[clean_u]
        return "", ""

    p_target = posix_path or default_posix_cred_path()
    _, posix_accounts = _read_posix_store(p_target)
    should_use_kc = (posix_path is None) if use_keychain is None else bool(use_keychain)
    if plat == "darwin" and should_use_kc:
        try:
            ku, kp = _keychain_load(account=clean_u, run_fn=security_run_fn)
            if ku and kp:
                idx_path = _resolve_accounts_path(accounts_path=accounts_path, posix_path=posix_path, platform=plat)
                idx = _load_account_index(idx_path)
                accts = idx["accounts"]
                if ku not in accts:
                    accts.append(ku)
                _save_account_index(idx_path, ku, accts, platform=plat)
                if clean_u in posix_accounts:
                    remaining_posix = {u: p for u, p in posix_accounts.items() if u != clean_u}
                    try:
                        if not remaining_posix:
                            if p_target.is_file():
                                p_target.unlink()
                        else:
                            _write_posix_store(p_target, next(iter(remaining_posix)), remaining_posix)
                    except Exception:
                        pass
                return ku, kp
        except Exception:
            pass

    if clean_u in posix_accounts:
        _write_posix_store(p_target, clean_u, posix_accounts)
        if plat == "darwin" and should_use_kc:
            try:
                idx_path = _resolve_accounts_path(accounts_path=accounts_path, posix_path=posix_path, platform=plat)
                idx = _load_account_index(idx_path)
                accts = idx["accounts"]
                if clean_u not in accts:
                    accts.append(clean_u)
                _save_account_index(idx_path, clean_u, accts, platform=plat)
            except Exception:
                pass
        return clean_u, posix_accounts[clean_u]

    return "", ""


def remove_saved_account(
    username: str,
    *,
    platform: Optional[str] = None,
    win_path: Optional[Path] = None,
    posix_path: Optional[Path] = None,
    accounts_path: Optional[Path] = None,
    use_keychain: Optional[bool] = None,
    security_run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> None:
    """Delete one saved account while preserving any remaining saved accounts."""
    clean_u = str(username or "").strip().upper()
    if not clean_u:
        return
    plat = platform or sys.platform

    if plat == "win32":
        w_target = win_path or default_windows_cred_path()
        active_u, accounts = _read_windows_store(w_target)
        if clean_u in accounts:
            del accounts[clean_u]
            next_active = active_u if active_u != clean_u else next(iter(accounts), "")
            _write_windows_store(w_target, next_active, accounts)
        if win_path is None and posix_path is None:
            clear_portal_session(clean_u, platform=plat)
        return

    if win_path is None and posix_path is None:
        clear_portal_session(clean_u, platform=plat)

    should_use_kc = (posix_path is None) if use_keychain is None else bool(use_keychain)
    if plat == "darwin" and should_use_kc:
        try:
            _keychain_delete(account=clean_u, run_fn=security_run_fn)
            _keychain_delete(service=WIFI_KEYCHAIN_SERVICE, account=clean_u, run_fn=security_run_fn)
        except Exception:
            pass
        idx_path = _resolve_accounts_path(accounts_path=accounts_path, posix_path=posix_path, platform=plat)
        idx = _load_account_index(idx_path)
        remaining = [a for a in idx["accounts"] if a != clean_u]
        next_active = idx["active"] if idx["active"] in remaining else (remaining[0] if remaining else "")
        _save_account_index(idx_path, next_active, remaining, platform=plat)

    p_target = posix_path or default_posix_cred_path()
    if p_target.is_file():
        active_u, accounts = _read_posix_store(p_target)
        if clean_u in accounts:
            del accounts[clean_u]
            next_active = active_u if active_u != clean_u else next(iter(accounts), "")
            _write_posix_store(p_target, next_active, accounts)


def clear_credentials(
    *,
    platform: Optional[str] = None,
    win_path: Optional[Path] = None,
    posix_path: Optional[Path] = None,
    accounts_path: Optional[Path] = None,
    use_keychain: Optional[bool] = None,
    security_run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> None:
    plat = platform or sys.platform
    should_use_kc = (posix_path is None) if use_keychain is None else bool(use_keychain)
    if plat == "darwin" and should_use_kc:
        try:
            _keychain_delete(run_fn=security_run_fn)
            _keychain_delete(service=WIFI_KEYCHAIN_SERVICE, run_fn=security_run_fn)
        except Exception:
            pass
    idx_path = _resolve_accounts_path(accounts_path=accounts_path, posix_path=posix_path, platform=plat)
    targets = [posix_path or default_posix_cred_path(), idx_path]
    if plat == "win32":
        targets.append(win_path or default_windows_cred_path())
    for t in targets:
        try:
            if t.exists():
                t.unlink()
        except Exception:
            pass
    if win_path is None and posix_path is None:
        clear_portal_session(None, platform=plat)


def save_wifi_password(
    username: str,
    wifi_password: str,
    *,
    platform: Optional[str] = None,
    win_path: Optional[Path] = None,
    posix_path: Optional[Path] = None,
    use_keychain: Optional[bool] = None,
    security_run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> bool:
    """Save (or clear when blank) an optional separate Campus Wi-Fi / Srun password for ``username``."""
    clean_u = str(username or "").strip().upper()
    if not clean_u:
        return False
    clean_wp = str(wifi_password or "").replace("\r", "").replace("\n", "")
    if not clean_wp:
        clear_wifi_password(
            clean_u,
            platform=platform,
            win_path=win_path,
            posix_path=posix_path,
            use_keychain=use_keychain,
            security_run_fn=security_run_fn,
        )
        return True

    plat = platform or sys.platform
    if plat == "win32":
        w_target = win_path or default_windows_cred_path()
        active_u, accounts = _read_windows_store(w_target)
        if not accounts or clean_u not in accounts:
            return False
        wifi_enc: Dict[str, str] = {}
        try:
            raw = json.loads(w_target.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("wifi_accounts"), dict):
                wifi_enc = {str(k).strip().upper(): str(v) for k, v in raw["wifi_accounts"].items() if v}
        except Exception:
            pass
        wifi_enc[clean_u] = _dpapi_protect(clean_wp)
        _write_windows_store(w_target, active_u or clean_u, accounts, wifi_accounts_enc=wifi_enc)
        return True

    should_use_kc = (posix_path is None) if use_keychain is None else bool(use_keychain)
    if plat == "darwin" and should_use_kc:
        try:
            if _keychain_save(clean_u, clean_wp, service=WIFI_KEYCHAIN_SERVICE, run_fn=security_run_fn):
                return True
        except Exception:
            pass

    p_target = posix_path or default_posix_cred_path()
    active_u, accounts = _read_posix_store(p_target)
    if not accounts or clean_u not in accounts:
        return False
    wifi_map = _read_posix_wifi_map(p_target)
    wifi_map[clean_u] = clean_wp
    _write_posix_store(p_target, active_u or clean_u, accounts, wifi_accounts=wifi_map)
    return True


def clear_wifi_password(
    username: Optional[str] = None,
    *,
    platform: Optional[str] = None,
    win_path: Optional[Path] = None,
    posix_path: Optional[Path] = None,
    use_keychain: Optional[bool] = None,
    security_run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> None:
    """Remove a separate Campus Wi-Fi password for ``username`` (or all users when None)."""
    clean_u = str(username or "").strip().upper()
    plat = platform or sys.platform
    if plat == "win32":
        w_target = win_path or default_windows_cred_path()
        if not w_target.is_file():
            return
        active_u, accounts = _read_windows_store(w_target)
        if not accounts:
            return
        wifi_enc: Dict[str, str] = {}
        if clean_u:
            try:
                raw = json.loads(w_target.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("wifi_accounts"), dict):
                    wifi_enc = {
                        str(k).strip().upper(): str(v)
                        for k, v in raw["wifi_accounts"].items()
                        if str(k).strip().upper() != clean_u and v
                    }
            except Exception:
                wifi_enc = {}
        _write_windows_store(w_target, active_u, accounts, wifi_accounts_enc=wifi_enc)
        return

    should_use_kc = (posix_path is None) if use_keychain is None else bool(use_keychain)
    if plat == "darwin" and should_use_kc:
        try:
            _keychain_delete(service=WIFI_KEYCHAIN_SERVICE, account=clean_u or None, run_fn=security_run_fn)
        except Exception:
            pass

    p_target = posix_path or default_posix_cred_path()
    if p_target.is_file():
        active_u, accounts = _read_posix_store(p_target)
        if accounts:
            wifi_map = {u: pw for u, pw in _read_posix_wifi_map(p_target).items() if clean_u and u != clean_u}
            _write_posix_store(p_target, active_u, accounts, wifi_accounts=wifi_map)


def load_wifi_password(
    username: str,
    cas_password: str = "",
    *,
    env: Optional[Dict[str, str]] = None,
    platform: Optional[str] = None,
    win_path: Optional[Path] = None,
    posix_path: Optional[Path] = None,
    use_keychain: Optional[bool] = None,
    security_run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> str:
    """Return custom Campus Wi-Fi / Srun password for ``username``, or fall back to ``cas_password``."""
    env_map = env if env is not None else os.environ
    env_wp = str(env_map.get("XMUM_WIFI_PASSWORD") or "").strip("\r\n")
    if env_wp:
        return env_wp

    clean_u = str(username or "").strip().upper()
    if not clean_u:
        return cas_password

    plat = platform or sys.platform
    if plat == "win32":
        w_target = win_path or default_windows_cred_path()
        if w_target.is_file():
            try:
                raw = json.loads(w_target.read_text(encoding="utf-8"))
                wmap = raw.get("wifi_accounts") if isinstance(raw, dict) else None
                if isinstance(wmap, dict):
                    blob = wmap.get(clean_u)
                    if blob:
                        pw = _dpapi_unprotect(str(blob))
                        if pw:
                            return pw
            except Exception:
                pass
        return cas_password

    should_use_kc = (posix_path is None) if use_keychain is None else bool(use_keychain)
    if plat == "darwin" and should_use_kc:
        try:
            ku, kp = _keychain_load(service=WIFI_KEYCHAIN_SERVICE, account=clean_u, run_fn=security_run_fn)
            if ku and kp:
                return kp
        except Exception:
            pass

    p_target = posix_path or default_posix_cred_path()
    if p_target.is_file():
        pw = _read_posix_wifi_map(p_target).get(clean_u, "")
        if pw:
            return pw

    return cas_password


def has_custom_wifi_password(
    username: str,
    *,
    env: Optional[Dict[str, str]] = None,
    platform: Optional[str] = None,
    win_path: Optional[Path] = None,
    posix_path: Optional[Path] = None,
    use_keychain: Optional[bool] = None,
    security_run_fn: Optional[Callable[..., tuple[int, str, str]]] = None,
) -> bool:
    """Return True if ``username`` has a separate Campus Wi-Fi password saved."""
    return bool(
        load_wifi_password(
            username,
            cas_password="",
            env=env,
            platform=platform,
            win_path=win_path,
            posix_path=posix_path,
            use_keychain=use_keychain,
            security_run_fn=security_run_fn,
        )
    )


_DEFAULT_PREFS: Dict[str, Any] = {
    "refresh_wifi": True,
    "watch_enabled": True,
    "sync_room_ap": True,
    "auto_checkin_ap": False,
    "auto_update": True,
    "class_reminders": True,
}


def default_prefs_path(platform: Optional[str] = None) -> Path:
    return app_data_path("prefs.json", ".xmum-attendance-prefs.json", platform=platform)


def load_prefs(prefs_path: Optional[Path] = None, platform: Optional[str] = None) -> Dict[str, Any]:
    out = dict(_DEFAULT_PREFS)
    target = prefs_path or default_prefs_path(platform=platform)
    if target.is_file():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                out.update(raw)
        except Exception:
            pass
    return out


def save_prefs(
    prefs: Dict[str, Any],
    prefs_path: Optional[Path] = None,
    platform: Optional[str] = None,
) -> Path:
    target = prefs_path or default_prefs_path(platform=platform)
    merged = dict(_DEFAULT_PREFS)
    merged.update(prefs or {})
    return atomic_write_json(target, merged, platform=platform)


_OFFLINE_CACHE_TTL_SEC = 21 * 24 * 3600
_CACHED_CLASS_FIELDS = (
    "arrangeDate",
    "week",
    "courseId",
    "courseCode",
    "courseName",
    "openGroupName",
    "roomName",
    "roomNumber",
    "startClassTime",
    "endClassTime",
    "startTime",
    "endTime",
    "settingId",
    "attendanceStatus",
    "signInStatus",
    "studentCourseSign",
    "backGroundColor",
    "studentOtherStatus",
    "notEnrolled",
    "attendanceMethod",
    "attendanceStatusName",
    "isEnd",
    "teacherMarkedAbsentLocked",
)


def default_schedule_cache_path(platform: Optional[str] = None) -> Path:
    return app_data_path("schedule-cache.json", ".xmum-attendance-schedule-cache.json", platform=platform)


def _sanitize_cached_class(row: Dict[str, Any]) -> Dict[str, Any]:
    return {k: row[k] for k in _CACHED_CLASS_FIELDS if k in row and row[k] is not None}


def load_schedule_cache(
    username: str,
    *,
    cache_path: Optional[Path] = None,
    platform: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Load persisted offline timetable/calendar/stats for a student (never stores credentials)."""
    user = str(username or "").strip().upper()
    if not user:
        return None
    target = cache_path or default_schedule_cache_path(platform=platform)
    with _SCHEDULE_CACHE_LOCK:
        if not target.is_file():
            return None
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            return None
    try:
        if not isinstance(raw, dict):
            return None
        acct = (raw.get("accounts") or {}).get(user)
        if not isinstance(acct, dict):
            return None
        ts = float(acct.get("updatedAt") or 0)
        ref_now = float(now_ts) if now_ts is not None else time.time()
        if ts <= 0 or (ref_now - ts) > _OFFLINE_CACHE_TTL_SEC:
            return None
        return acct
    except Exception:
        return None


def save_schedule_cache(
    username: str,
    snapshot: Dict[str, Any],
    *,
    cache_path: Optional[Path] = None,
    platform: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> Optional[Path]:
    """Persist sanitized schedule/calendar/stats locally for instant offline viewing."""
    user = str(username or "").strip().upper()
    if not user or not isinstance(snapshot, dict):
        return None
    target = cache_path or default_schedule_cache_path(platform=platform)
    with _SCHEDULE_CACHE_LOCK:
        existing_accounts: Dict[str, Any] = {}
        if target.is_file():
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("accounts"), dict):
                    existing_accounts = dict(raw["accounts"])
            except Exception:
                existing_accounts = {}

        days_in = snapshot.get("days") or {}
        clean_days: Dict[str, List[Dict[str, Any]]] = {}
        if isinstance(days_in, dict):
            for date_iso, rows in days_in.items():
                d = str(date_iso or "").strip()[:10]
                if len(d) != 10 or not isinstance(rows, list):
                    continue
                clean_days[d] = [_sanitize_cached_class(r) for r in rows if isinstance(r, dict)]

        entry: Dict[str, Any] = {
            "updatedAt": int(now_ts if now_ts is not None else time.time()),
            "semesterId": str(snapshot.get("semesterId") or ""),
            "days": clean_days,
        }
        if isinstance(snapshot.get("calendar"), dict):
            entry["calendar"] = snapshot["calendar"]
        if isinstance(snapshot.get("stats"), dict):
            entry["stats"] = snapshot["stats"]

        existing_accounts[user] = entry
        # Cap stored accounts to the 4 most recently updated
        if len(existing_accounts) > 4:
            ordered = sorted(
                existing_accounts.items(),
                key=lambda kv: float((kv[1] or {}).get("updatedAt") or 0),
                reverse=True,
            )[:4]
            existing_accounts = dict(ordered)

        payload = {"version": 1, "accounts": existing_accounts}
        return atomic_write_json(target, payload, platform=platform, indent=None, ensure_ascii=False)


def clear_schedule_cache(
    username: Optional[str] = None,
    *,
    cache_path: Optional[Path] = None,
    platform: Optional[str] = None,
) -> None:
    target = cache_path or default_schedule_cache_path(platform=platform)
    with _SCHEDULE_CACHE_LOCK:
        if not target.is_file():
            return
        if not username:
            try:
                target.unlink()
            except Exception:
                pass
            return
        user = str(username).strip().upper()
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("accounts"), dict):
                raw["accounts"].pop(user, None)
                if not raw["accounts"]:
                    target.unlink(missing_ok=True)
                else:
                    atomic_write_json(target, raw, platform=platform, indent=None, ensure_ascii=False)
        except Exception:
            pass


_PORTAL_SESSION_TTL_SEC = 4 * 3600
_SEMESTER_CACHE_TTL_SEC = 14 * 24 * 3600
_OPEN_CLASS_CACHE_TTL_SEC = 180.0


def default_session_cache_path(platform: Optional[str] = None) -> Path:
    return app_data_path("session.json", ".xmum-attendance-session.json", platform=platform)


def _read_session_store(target: Path, plat: str) -> Dict[str, Any]:
    if not target.is_file():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    if plat == "win32" and raw.get("dpapi"):
        try:
            unwrapped = json.loads(_dpapi_unprotect(str(raw["dpapi"])))
            if isinstance(unwrapped, dict) and isinstance(unwrapped.get("accounts"), dict):
                return dict(unwrapped["accounts"])
        except Exception:
            return {}
        return {}
    accts = raw.get("accounts")
    return dict(accts) if isinstance(accts, dict) else {}


def _write_session_store(target: Path, accounts: Dict[str, Any], plat: str) -> Optional[Path]:
    if not accounts:
        try:
            if target.exists():
                target.unlink()
        except Exception:
            pass
        return None
    if len(accounts) > 4:
        ordered = sorted(
            accounts.items(),
            key=lambda kv: float((kv[1] or {}).get("savedAt") or (kv[1] or {}).get("semesterSavedAt") or 0),
            reverse=True,
        )[:4]
        accounts = dict(ordered)
    inner = {"version": 1, "accounts": accounts}
    if plat == "win32":
        try:
            cipher = _dpapi_protect(json.dumps(inner, separators=(",", ":"), ensure_ascii=False))
            return atomic_write_json(target, {"version": 1, "dpapi": cipher}, platform=plat, indent=None)
        except Exception:
            return None
    return atomic_write_json(target, inner, platform=plat, indent=None, ensure_ascii=False, mode=0o600)


def load_portal_session(
    username: str,
    *,
    cache_path: Optional[Path] = None,
    platform: Optional[str] = None,
    now_ts: Optional[float] = None,
    today_iso: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Load persisted Academic Portal session token/cookies, semester ID, and optional fresh (<3m) open class."""
    user = str(username or "").strip().upper()
    if not user:
        return None
    plat = platform or sys.platform
    target = cache_path or default_session_cache_path(platform=plat)
    with _SESSION_CACHE_LOCK:
        accounts = _read_session_store(target, plat)
    entry = accounts.get(user)
    if not isinstance(entry, dict):
        return None

    ref_now = float(now_ts) if now_ts is not None else time.time()
    saved_at = float(entry.get("savedAt") or 0.0)
    sem_saved_at = float(entry.get("semesterSavedAt") or saved_at or 0.0)
    sem_id = str(entry.get("semesterId") or "").strip()
    sem_valid = bool(sem_id) and sem_saved_at > 0 and 0.0 <= (ref_now - sem_saved_at) <= _SEMESTER_CACHE_TTL_SEC

    auth_token = str(entry.get("authToken") or "").strip()
    sess_valid = bool(auth_token) and saved_at > 0 and 0.0 <= (ref_now - saved_at) <= _PORTAL_SESSION_TTL_SEC

    if not sess_valid and not sem_valid:
        return None

    out: Dict[str, Any] = {
        "session_valid": sess_valid,
        "semester_id": sem_id if sem_valid else "",
        "semester_saved_at": sem_saved_at if sem_valid else 0.0,
    }
    if sess_valid:
        out["auth_token"] = auth_token
        out["cookies"] = list(entry.get("cookies") or []) if isinstance(entry.get("cookies"), list) else []
        out["extra_headers"] = dict(entry.get("extraHeaders") or {}) if isinstance(entry.get("extraHeaders"), dict) else {}
        out["saved_at"] = saved_at
        raw_open = entry.get("openClass")
        open_saved_at = float(entry.get("openClassSavedAt") or 0.0)
        if (
            isinstance(raw_open, dict)
            and raw_open.get("settingId")
            and open_saved_at > 0.0
            and 0.0 <= (ref_now - open_saved_at) <= _OPEN_CLASS_CACHE_TTL_SEC
        ):
            open_date = str(raw_open.get("arrangeDate") or raw_open.get("dateIso") or "").strip()[:10]
            if not today_iso or not open_date or open_date == str(today_iso).strip()[:10]:
                out["open_class"] = dict(raw_open)
                out["open_class_saved_at"] = open_saved_at
    return out


def save_portal_session(
    username: str,
    payload: Dict[str, Any],
    *,
    semester_id: str = "",
    open_class: Optional[Dict[str, Any]] = None,
    clear_open_class: bool = False,
    cache_path: Optional[Path] = None,
    platform: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> Optional[Path]:
    """Persist encrypted/0600 Academic Portal session token, cookies, semester ID, and optional open class slot."""
    user = str(username or "").strip().upper()
    if not user or not isinstance(payload, dict):
        return None
    auth_token = str(payload.get("auth_token") or payload.get("authToken") or "").strip()
    sem_clean = str(semester_id or payload.get("semester_id") or payload.get("semesterId") or "").strip()
    if not auth_token and not sem_clean and open_class is None and not clear_open_class:
        return None

    plat = platform or sys.platform
    target = cache_path or default_session_cache_path(platform=plat)
    ref_now = int(now_ts if now_ts is not None else time.time())

    with _SESSION_CACHE_LOCK:
        accounts = _read_session_store(target, plat)
        prev = accounts.get(user) if isinstance(accounts.get(user), dict) else {}
        entry: Dict[str, Any] = dict(prev)
        if auth_token:
            entry["authToken"] = auth_token
            raw_cookies = payload.get("cookies")
            entry["cookies"] = list(raw_cookies) if isinstance(raw_cookies, list) else []
            raw_hdrs = payload.get("extra_headers") if isinstance(payload.get("extra_headers"), dict) else payload.get("extraHeaders")
            entry["extraHeaders"] = {str(k): str(v) for k, v in (raw_hdrs or {}).items() if k and v}
            entry["savedAt"] = ref_now
        if sem_clean:
            entry["semesterId"] = sem_clean
            entry["semesterSavedAt"] = ref_now
        if clear_open_class:
            entry.pop("openClass", None)
            entry.pop("openClassSavedAt", None)
        elif isinstance(open_class, dict) and str(open_class.get("settingId") or "").strip():
            entry["openClass"] = {
                "settingId": str(open_class.get("settingId") or "").strip(),
                "courseCode": str(open_class.get("courseCode") or "").strip(),
                "courseName": str(open_class.get("courseName") or "").strip(),
                "roomName": str(open_class.get("roomName") or "").strip(),
                "roomNumber": str(open_class.get("roomNumber") or open_class.get("roomIdRanges") or "").strip(),
                "arrangeDate": str(open_class.get("arrangeDate") or open_class.get("dateIso") or "").strip()[:10],
                "startClassTime": str(open_class.get("startClassTime") or open_class.get("startTime") or "").strip()[:5],
                "endClassTime": str(open_class.get("endClassTime") or open_class.get("endTime") or "").strip()[:5],
                "attendanceStatus": str(open_class.get("attendanceStatus") if open_class.get("attendanceStatus") is not None else "0").strip() or "0",
                "signInStatus": str(open_class.get("signInStatus") if open_class.get("signInStatus") is not None else "0").strip() or "0",
                "studentCourseSign": str(open_class.get("studentCourseSign") or "").strip(),
                "backGroundColor": str(open_class.get("backGroundColor") or "").strip(),
                "studentOtherStatus": str(open_class.get("studentOtherStatus") or "").strip(),
                "notEnrolled": bool(open_class.get("notEnrolled", False)),
                "attendanceMethod": str(open_class.get("attendanceMethod") or "").strip(),
                "attendanceStatusName": str(open_class.get("attendanceStatusName") or "").strip(),
            }
            entry["openClassSavedAt"] = ref_now
        accounts[user] = entry
        try:
            return _write_session_store(target, accounts, plat)
        except Exception:
            return None


def clear_cached_open_class(
    username: str,
    *,
    cache_path: Optional[Path] = None,
    platform: Optional[str] = None,
) -> None:
    """Clear only the short-TTL cached open class slot while preserving the warm portal session."""
    user = str(username or "").strip().upper()
    if not user:
        return
    plat = platform or sys.platform
    target = cache_path or default_session_cache_path(platform=plat)
    with _SESSION_CACHE_LOCK:
        if not target.is_file():
            return
        accounts = _read_session_store(target, plat)
        entry = accounts.get(user)
        if isinstance(entry, dict) and ("openClass" in entry or "openClassSavedAt" in entry):
            entry = dict(entry)
            entry.pop("openClass", None)
            entry.pop("openClassSavedAt", None)
            accounts[user] = entry
            try:
                _write_session_store(target, accounts, plat)
            except Exception:
                pass


def clear_portal_session(
    username: Optional[str] = None,
    *,
    cache_path: Optional[Path] = None,
    platform: Optional[str] = None,
) -> None:
    """Clear persisted portal session(s) from disk."""
    plat = platform or sys.platform
    target = cache_path or default_session_cache_path(platform=plat)
    with _SESSION_CACHE_LOCK:
        if not target.is_file():
            return
        if not username:
            try:
                target.unlink()
            except Exception:
                pass
            return
        user = str(username).strip().upper()
        try:
            accounts = _read_session_store(target, plat)
            if user in accounts:
                accounts.pop(user, None)
                _write_session_store(target, accounts, plat)
        except Exception:
            pass

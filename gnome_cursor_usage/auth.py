"""Cursor web session resolution (adapted from cursor-usage, MIT)."""

import base64
import ctypes
import ctypes.util
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

KEYCHAIN_SERVICE = "cursor-access-token"
KEYCHAIN_ACCOUNT = "cursor-user"


class SessionNotFound(RuntimeError):
    """No usable session token was found."""


def _jwt_claims(token):
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def _cookie_id(claims):
    sub = claims.get("sub")
    return sub.split("|")[-1] if sub else None


def describe_token_format(token):
    """Descreve o formato de um token sem expor o valor."""
    if not token:
        return "vazio"
    parts = token.split(".")
    if len(parts) == 3:
        return "JWT de 3 partes, mas sem claim 'sub' utilizavel"
    segs = token.split(":")
    if len(segs) == 3:
        try:
            raw = base64.b64decode(segs[2] + "=" * (-len(segs[2]) % 4))
            prefix = raw[:3]
            if prefix in (b"v10", b"v11"):
                return "blob %s do Chromium (criptografado)" % prefix.decode()
            return "3 segmentos, %d bytes" % len(raw)
        except Exception:
            return "%d segmentos separados por ':'" % len(segs)
    if len(segs) > 1:
        return "%d segmentos separados por ':'" % len(segs)
    return "1 segmento de %d caracteres" % len(token)


# Electron safeStorage on Linux is Chromium OSCrypt: the state.vscdb value is
# "cursor-safe-storage:v1:" + base64(prefix + AES-128-CBC). The prefix is
# "v11" when the key comes from the login keyring and "v10" for the
# keyring-less password "peanuts". PBKDF2-HMAC-SHA1, salt "saltysalt",
# 1 iteration, 16-byte key, IV of 16 spaces.
_OSCRYPT_SCHEMA = "chrome_libsecret_os_crypt_password_v2"
_OSCRYPT_SALT = b"saltysalt"
_OSCRYPT_IV = b" " * 16
_OSCRYPT_BASIC_PASSWORD = "peanuts"
_LINUX_OSCRYPT_ITERATIONS = 1
_MAC_OSCRYPT_ITERATIONS = 1003
_libcrypto = None
_libcrypto_failed = False
_cached_safe_storage_password = None


def _load_libcrypto():
    global _libcrypto, _libcrypto_failed
    if _libcrypto is not None:
        return _libcrypto
    if _libcrypto_failed:
        return None
    name = ctypes.util.find_library("crypto")
    if not name:
        _libcrypto_failed = True
        return None
    try:
        lib = ctypes.CDLL(name)
        lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
        lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
        lib.EVP_aes_128_cbc.restype = ctypes.c_void_p
        lib.EVP_DecryptInit_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        lib.EVP_DecryptInit_ex.restype = ctypes.c_int
        lib.EVP_DecryptUpdate.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        lib.EVP_DecryptUpdate.restype = ctypes.c_int
        lib.EVP_DecryptFinal_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
        ]
        lib.EVP_DecryptFinal_ex.restype = ctypes.c_int
    except (OSError, AttributeError):
        _libcrypto_failed = True
        return None
    _libcrypto = lib
    return lib


def _aes128_cbc_decrypt(key, iv, ciphertext):
    """Decrypt one AES-128-CBC payload. Returns None on bad padding or key."""
    if len(key) != 16 or len(iv) != 16 or not ciphertext:
        return None
    lib = _load_libcrypto()
    if lib is None:
        return None
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        return None
    inbuf = ctypes.create_string_buffer(ciphertext)
    out = ctypes.create_string_buffer(len(ciphertext) + 16)
    keybuf = ctypes.create_string_buffer(key)
    ivbuf = ctypes.create_string_buffer(iv)
    try:
        if not lib.EVP_DecryptInit_ex(
            ctx,
            lib.EVP_aes_128_cbc(),
            None,
            ctypes.addressof(keybuf),
            ctypes.addressof(ivbuf),
        ):
            return None
        out1 = ctypes.c_int()
        if not lib.EVP_DecryptUpdate(
            ctx,
            ctypes.addressof(out),
            ctypes.byref(out1),
            ctypes.addressof(inbuf),
            len(ciphertext),
        ):
            return None
        out2 = ctypes.c_int()
        if not lib.EVP_DecryptFinal_ex(
            ctx,
            ctypes.addressof(out) + out1.value,
            ctypes.byref(out2),
        ):
            return None
        return out.raw[: out1.value + out2.value]
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


def _b64decode(data):
    data = (data or "").strip()
    if not data:
        return None
    data += "=" * (-len(data) % 4)
    for fn in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            return fn(data)
        except Exception:
            continue
    return None


def _chromium_blob(token):
    """Return the raw v10/v11 ciphertext, or None if this is not safe storage."""
    if not token:
        return None
    text = token.strip()
    if text.startswith("{") and "Buffer" in text[:80]:
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = None
        data = parsed.get("data") if isinstance(parsed, dict) else None
        if isinstance(data, list) and data and all(isinstance(n, int) for n in data):
            try:
                raw = bytes(data)
            except ValueError:
                raw = b""
            if raw[:3] in (b"v10", b"v11"):
                return raw
    parts = text.split(":")
    # cursor-safe-storage:v1:<base64>, or any 3-part value whose last
    # segment is a v10/v11 ciphertext. A session cookie uses "::" and is
    # handled before this runs.
    if len(parts) >= 3:
        raw = _b64decode(parts[-1])
        if raw and raw[:3] in (b"v10", b"v11"):
            return raw
    return None


def _secret_tool_lookup(attrs):
    if shutil.which("secret-tool") is None:
        return None
    try:
        out = subprocess.run(
            ["secret-tool", "lookup", *attrs],
            capture_output=True,
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0 or not out.stdout:
        return None
    try:
        text = out.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None
    # secret-tool appends a single trailing newline; the password itself is
    # base64 and must not be stripped of other characters.
    if text.endswith("\n"):
        text = text[:-1]
    return text or None


def _remember_password(found, text):
    if not text or text in found:
        return
    found.append(text)


def _from_secretstorage():
    """Read OSCrypt passwords via python3-secretstorage. Never logged."""
    try:
        import secretstorage
    except Exception:
        return []
    precise = (
        {"xdg:schema": _OSCRYPT_SCHEMA, "application": "cursor"},
        {"xdg:schema": _OSCRYPT_SCHEMA, "application": "Cursor"},
        {"service": "Cursor Safe Storage", "account": "Cursor"},
        {"service": "Cursor Safe Storage", "account": "cursor"},
    )
    broad = (
        {"application": "cursor"},
        {"application": "Cursor"},
        {"service": "Chromium Safe Storage", "account": "Chromium"},
    )
    try:
        bus = secretstorage.dbus_init()
    except Exception:
        return []

    def collect(specs):
        found = []
        for attrs in specs:
            try:
                items = list(secretstorage.search_items(bus, attrs))
            except Exception:
                continue
            for item in items:
                try:
                    if item.is_locked():
                        item.unlock()
                    raw = item.get_secret()
                except Exception:
                    continue
                if isinstance(raw, str):
                    text = raw
                elif isinstance(raw, (bytes, bytearray)):
                    try:
                        text = bytes(raw).decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                else:
                    continue
                if text.endswith("\n"):
                    text = text[:-1]
                _remember_password(found, text)
        return found

    found = collect(precise)
    if found:
        return found
    return collect(broad)


def _linux_safe_storage_passwords():
    """Passwords Cursor may have stored for OSCrypt. Never logged."""
    global _cached_safe_storage_password
    if _cached_safe_storage_password:
        return [_cached_safe_storage_password]
    specs = (
        ["xdg:schema", _OSCRYPT_SCHEMA, "application", "cursor"],
        ["xdg:schema", _OSCRYPT_SCHEMA, "application", "Cursor"],
        ["application", "cursor"],
        ["application", "Cursor"],
        ["service", "Cursor Safe Storage", "account", "Cursor"],
        ["service", "Cursor Safe Storage", "account", "cursor"],
        ["service", "Chromium Safe Storage", "account", "Chromium"],
    )
    found = []
    if shutil.which("secret-tool"):
        for attrs in specs:
            _remember_password(found, _secret_tool_lookup(attrs))
        if found:
            return found
    for pw in _from_secretstorage():
        _remember_password(found, pw)
    return found


def _macos_safe_storage_password():
    global _cached_safe_storage_password
    if _cached_safe_storage_password:
        return _cached_safe_storage_password
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", "Cursor Safe Storage", "-w"],
            capture_output=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0 or not out.stdout:
        return None
    text = out.stdout.decode("utf-8", "replace")
    if text.endswith("\n"):
        text = text[:-1]
    return text or None


def _looks_like_session(text):
    if not text or "\x00" in text:
        return False
    if "::" in text:
        return True
    parts = text.split(".")
    return len(parts) == 3 and parts[0].startswith("eyJ")


def _decrypt_safe_storage(token):
    """Decrypt an Electron safeStorage blob.

    Returns (plaintext, None) on success, (None, None) when `token` is not a
    safe-storage blob, or (None, reason) when it is but could not be opened.
    The reason is a short sentence with no secret material.
    """
    global _cached_safe_storage_password
    blob = _chromium_blob(token)
    if blob is None:
        return None, None
    if _load_libcrypto() is None:
        return None, "OpenSSL libcrypto is not available to decrypt it."

    if sys.platform == "darwin":
        passwords = []
        mac = _macos_safe_storage_password()
        if mac:
            passwords.append(mac)
        iterations = _MAC_OSCRYPT_ITERATIONS
    elif sys.platform.startswith("win"):
        return None, "Windows DPAPI safe storage is not decrypted here."
    else:
        passwords = _linux_safe_storage_passwords()
        iterations = _LINUX_OSCRYPT_ITERATIONS
        if not passwords and shutil.which("secret-tool") is None:
            try:
                import secretstorage  # noqa: F401
            except Exception:
                return None, (
                    "secret-tool is not installed and this Python cannot "
                    "import secretstorage, so the keyring password cannot "
                    "be read. Run gnome-cursor-usage --check (it uses "
                    "/usr/bin/python3)."
                )
        if _OSCRYPT_BASIC_PASSWORD not in passwords:
            passwords.append(_OSCRYPT_BASIC_PASSWORD)

    if not passwords or passwords == [_OSCRYPT_BASIC_PASSWORD]:
        keyring_missing = sys.platform != "darwin" and not sys.platform.startswith("win")
    else:
        keyring_missing = False

    for password in passwords:
        key = hashlib.pbkdf2_hmac(
            "sha1",
            password.encode("utf-8"),
            _OSCRYPT_SALT,
            iterations,
            dklen=16,
        )
        plain = _aes128_cbc_decrypt(key, _OSCRYPT_IV, blob[3:])
        if not plain:
            continue
        try:
            text = plain.decode("utf-8")
        except UnicodeDecodeError:
            continue
        text = text.strip()
        if not _looks_like_session(text):
            continue
        if password != _OSCRYPT_BASIC_PASSWORD:
            _cached_safe_storage_password = password
        return text, None

    if keyring_missing and len(passwords) == 1:
        return None, (
            "the Cursor Safe Storage password was not found in the login "
            "keyring. Unlock the GNOME keyring and retry."
        )
    return None, "the keyring password did not decrypt the blob."


def _session_from_token(token):
    """Return a cookie value, \"API_KEY\", or None. Does not decrypt."""
    token = token.strip().replace("%3A%3A", "::")
    if "::" in token:
        return token
    claims = _jwt_claims(token)
    cid = _cookie_id(claims)
    if not cid:
        return None
    if claims.get("type") == "api_key_token":
        return "API_KEY"
    return "%s::%s" % (cid, token)


def _from_env():
    return os.environ.get("CURSOR_SESSION_TOKEN")


def token_file_path():
    """Optional file with the session cookie.

    Needed because the GNOME autostart entry does NOT inherit the login shell
    environment, so `export CURSOR_SESSION_TOKEN` in ~/.profile never reaches
    the daemon. A file read at each refresh always works.
    """
    override = os.environ.get("CURSOR_USAGE_TOKEN_FILE")
    if override:
        return Path(override)
    home = Path.home()
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    elif sys.platform.startswith("win"):
        base = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", home / ".config"))
    return base / "gnome-cursor-usage" / "token"


def _from_token_file():
    path = token_file_path()
    try:
        if not path.exists():
            return None
    except OSError:
        return None
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        # Aceita tanto "valor" quanto CURSOR_SESSION_TOKEN='valor'.
        # So corta no '=' nesse prefixo: um JWT tem '=' de padding.
        if line.startswith("CURSOR_SESSION_TOKEN="):
            line = line.split("=", 1)[1].strip()
        return line.strip().strip("'\"") or None
    return None


def _from_macos_keychain():
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return out.stdout.strip() or None
    except Exception:
        return None


def _from_keyring():
    try:
        import keyring
    except Exception:
        return None
    try:
        return keyring.get_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)
    except Exception:
        return None


def _state_db_candidates():
    home = Path.home()
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    elif sys.platform.startswith("win"):
        base = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", home / ".config"))
    for app in ("Cursor", "Cursor Nightly"):
        yield base / app / "User" / "globalStorage" / "state.vscdb"


def _from_state_db():
    for path in _state_db_candidates():
        if not path.exists():
            continue
        try:
            con = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
            try:
                row = con.execute(
                    "SELECT value FROM ItemTable WHERE key = ?",
                    ("cursorAuth/accessToken",),
                ).fetchone()
            finally:
                con.close()
        except Exception:
            continue
        if row and row[0]:
            value = row[0]
            if isinstance(value, bytes):
                value = value.decode("utf-8", "ignore")
            return value.strip().strip('"')
    return None


def _local_sources():
    """Local token lookup order.

    On Linux we skip python-keyring by default: KDE Wallet / Secret Service
    backends may show popups (e.g. kdewallet encrypted without GPG).
    Cursor state.vscdb is enough in practice.
    """
    if sys.platform == "darwin":
        return (
            ("macOS keychain", _from_macos_keychain),
            ("Cursor state DB", _from_state_db),
            ("OS keyring", _from_keyring),
        )
    # state.vscdb first: a stale --set-token file must not hide the live
    # Cursor session. The file remains the fallback when the blob cannot
    # be decrypted.
    sources = (
        ("Cursor state DB", _from_state_db),
        ("token file (%s)" % token_file_path(), _from_token_file),
        ("macOS keychain", _from_macos_keychain),
    )
    if os.environ.get("CURSOR_USAGE_TRY_KEYRING", "").strip() in ("1", "true", "yes"):
        return sources + (("OS keyring", _from_keyring),)
    return sources


def _consider_token(name, token, verbose):
    """Try one stored value.

    Returns (cookie, saw_api_key, unreadable). `unreadable` is
    (name, format, decrypt_problem) when the value cannot be used.
    """
    if not token:
        return None, False, None
    kind = None
    session = _session_from_token(token)
    problem = None
    if session is None:
        plain, problem = _decrypt_safe_storage(token)
        if plain:
            session = _session_from_token(plain)
            kind = "safe storage"
    if session == "API_KEY":
        return None, True, None
    if session:
        if verbose:
            suffix = " (safe storage)" if kind else ""
            print("[auth] %s%s" % (name, suffix), file=sys.stderr)
        return session, False, None
    return None, False, (name, describe_token_format(token), problem)


def resolve_cookie_value(verbose=False):
    tried = ["$CURSOR_SESSION_TOKEN"]
    saw_api_key = False
    unreadable = []       # fontes que acharam um token mas em formato nao-JWT

    env = _from_env()
    if env:
        cookie, api, bad = _consider_token("$CURSOR_SESSION_TOKEN", env, verbose)
        if cookie:
            return cookie
        if api:
            saw_api_key = True
        elif bad and bad[2]:
            unreadable.append(bad)

    for name, source in _local_sources():
        tried.append(name)
        token = source()
        if not token:
            continue
        cookie, api, bad = _consider_token(name, token, verbose)
        if cookie:
            return cookie
        if api:
            saw_api_key = True
            continue
        if bad:
            unreadable.append(bad)

    hint = ""
    if saw_api_key:
        hint = (
            "\nFound api_key_token (Agent API), but the usage dashboard "
            "requires a web session."
        )

    # Quando o problema real e o formato do token, a mensagem generica
    # ("log in") so confunde: o usuario JA esta logado. Mostra o fix acionavel.
    if unreadable:
        name, shape, problem = unreadable[0]
        for item in unreadable:
            if item[2]:
                name, shape, problem = item
                break
        from_file = name.startswith("token file") and not problem
        if from_file:
            raise SessionNotFound(
                "The value in the token file is not a usable session cookie.\n"
                "File  : %s\n"
                "Format: %s\n\n"
                "Expected either:\n"
                "  - the whole WorkosCursorSessionToken cookie (may contain '::'), or\n"
                "  - a raw JWT (starts with 'eyJ', two dots).\n\n"
                "Re-save it with:  gnome-cursor-usage --set-token"
                % (name, shape)
            )
        if problem:
            detail = "Automatic decrypt failed: %s\n\n" % problem
        else:
            detail = (
                "The stored session is not a usable JWT, and it is not an\n"
                "Electron safe-storage blob this tool can open.\n\n"
            )
        raise SessionNotFound(
            "Grok Build session found, but it cannot be used.\n"
            "Source: %s\n"
            "Format: %s\n\n"
            "%s"
            "You do not need to log in again in Grok Build. Unlock the\n"
            "GNOME keyring (so secret-tool can read Cursor Safe Storage) and\n"
            "run: gnome-cursor-usage --check\n\n"
            "If that still fails, save the browser cookie once:\n\n"
            "  1. Open https://cursor.com/dashboard/usage (logged in)\n"
            "  2. DevTools (F12) > Application > Cookies > https://cursor.com\n"
            "  3. Copy the value of WorkosCursorSessionToken\n"
            "  4. Run:  gnome-cursor-usage --set-token\n"
            "     (paste the value at the prompt; it is not echoed)\n\n"
            "The manual value is stored at %s with mode 600."
            % (name, shape, detail, token_file_path())
        )

    raise SessionNotFound(
        "Could not find a Grok Build session.\n"
        "Tried: %s.%s\n\n"
        "Log in to Grok Build or run: gnome-cursor-usage --set-token"
        % (", ".join(tried), hint)
    )

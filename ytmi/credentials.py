"""
The YouTube Music sign-in.

How signing in works
--------------------
YouTube Music has no public API for personal playlists, so (like ytmusicapi's
"browser" method) the importer reuses a signed-in browser session. The
important part is the `cookie` header, which is equivalent to being signed in
to your Google account in that browser. There are two ways to get it:

1. "Use my browser" (recommended): the cookies are read from the browser's
   own cookie store each time they are needed (see browsers.py). Only the
   choice of browser is saved (signin.json); no secret is stored anywhere,
   and the sign-in never goes stale while the browser stays signed in.
2. Pasting the request headers of one music.youtube.com request. That copy
   has to be stored, and it is treated as a password:

* It is stored in the operating system's keychain (Secret Service / KWallet /
  GNOME Keyring on Linux, Keychain on macOS, Credential Manager on Windows):
  encrypted at rest, unlocked with your login, not readable by other users.
* If no keychain is available (e.g. a headless server), it is stored in an
  encrypted file (scrypt + AES-256-GCM) protected by a passphrase you choose,
  readable only by you (0600).
* It is never written in plain text, never stored next to your song lists,
  never logged, and never sent to the web page. It only lives in memory while
  the program runs.
* Only the headers that are actually needed are stored (cookie,
  x-goog-authuser, x-goog-pageid); the non-secret ones are rebuilt on load.

To revoke access, sign out of YouTube in the browser you copied the headers
from (or remove that session in your Google account's security settings):
the stored cookie stops working immediately.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import sys
import zlib
from pathlib import Path

from . import constants as C

SERVICE = "ytmusic-import"
ACCOUNT = "youtube-music"
CHUNK = 1000            # keychain entries are split: Windows limits secrets to ~2.5 KB
ENC_FILE = "credentials.enc"
BROWSER_FILE = "signin.json"      # "use my browser": which browser, no secrets
MIN_PASSPHRASE = 10

# Headers that are kept (secret or account-selecting) ...
KEEP_HEADERS = ("cookie", "x-goog-authuser", "x-goog-pageid", "user-agent")
# ... and the non-secret ones that are rebuilt on load.
BASE_HEADERS = {
    "accept": "*/*",
    "content-type": "application/json",
    "origin": "https://music.youtube.com",
    "x-origin": "https://music.youtube.com",
    # ytmusicapi recomputes this hash from the cookie on every request; it
    # only needs to be present so the session is recognized as "browser" auth.
    "authorization": "SAPISIDHASH 0_0",
}
_SCRYPT = {"n": 2 ** 17, "r": 8, "p": 1}   # ~128 MiB, a fraction of a second
_AAD = b"ytmusic-import credentials v1"


class CredentialError(Exception):
    """Credentials missing, invalid or unreadable."""


class Locked(CredentialError):
    """The credentials are in the encrypted file: a passphrase is needed."""


# ============================================================
# Paths
# ============================================================

def config_dir() -> Path:
    """Per-user configuration folder (override with YTMI_CONFIG_DIR)."""
    env = os.environ.get("YTMI_CONFIG_DIR")
    if env:
        return Path(env).expanduser()
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home())
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "ytmusic-import"


def private_dir() -> Path:
    path = config_dir()
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path, 0o700)
    return path


def enc_path() -> Path:
    return config_dir() / ENC_FILE


def browser_path() -> Path:
    return config_dir() / BROWSER_FILE


# ============================================================
# Parsing what the user pasted
# ============================================================

def parse_headers(raw: str) -> dict:
    """
    Turns the pasted request headers (Firefox or Chrome format), or the JSON
    of a ytmusicapi browser.json file, into the minimal header set.
    """
    raw = (raw or "").strip()
    if not raw:
        raise CredentialError("Nothing was pasted.")

    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except ValueError as e:
            raise CredentialError("That is not valid JSON.") from e
        if not isinstance(data, dict):
            raise CredentialError("That is not valid JSON.")
        headers = {str(k).lower(): str(v) for k, v in data.items()}
    else:
        try:
            from ytmusicapi import setup
        except ImportError as e:
            raise CredentialError("ytmusicapi is not installed: pip install -r requirements.txt") from e
        try:
            headers = {k.lower(): v for k, v in json.loads(setup(filepath=None, headers_raw=raw)).items()}
        except Exception as e:
            raise CredentialError(f"Could not read the headers: {e}") from e

    return minimize(headers)


def minimize(headers: dict) -> dict:
    headers = {k.lower(): str(v).strip() for k, v in headers.items()}
    cookie = headers.get("cookie", "")
    if not cookie:
        raise CredentialError("The headers have no 'cookie' line. Copy the headers of a "
                              "'browse' request while signed in (see the instructions).")
    if "__Secure-3PAPISID=" not in cookie:
        raise CredentialError("The cookie has no __Secure-3PAPISID value: make sure you are "
                              "signed in to music.youtube.com and copy a 'browse' request.")
    out = {k: headers[k] for k in KEEP_HEADERS if headers.get(k)}
    out.setdefault("x-goog-authuser", "0")
    return out


def full_headers(stored: dict) -> dict:
    """The stored minimal headers plus the rebuilt non-secret ones."""
    return {**BASE_HEADERS, **stored}


# ============================================================
# Keychain backend
# ============================================================

def _keyring():
    try:
        import keyring
        from keyring.backends import fail
    except ImportError:
        return None
    try:
        kr = keyring.get_keyring()
    except Exception:
        return None
    if isinstance(kr, fail.Keyring) or kr.priority < 1:   # no usable backend
        return None
    return keyring


def keychain_name() -> str:
    kr = _keyring()
    if not kr:
        return ""
    return type(kr.get_keyring()).__module__.split(".")[-1]


def keychain_available() -> bool:
    return _keyring() is not None


def _kc_get(name: str) -> str | None:
    kr = _keyring()
    if not kr:
        return None
    try:
        return kr.get_password(SERVICE, name)
    except Exception as e:
        raise CredentialError(f"Could not read from the system keychain ({type(e).__name__}): "
                              "is it locked?") from e


def _kc_delete_all() -> bool:
    kr = _keyring()
    if not kr:
        return False
    meta = _kc_get(ACCOUNT)
    if meta is None:
        return False
    try:
        count = int(json.loads(meta).get("chunks", 0))
    except (ValueError, AttributeError):
        count = 0
    for name in [f"{ACCOUNT}#{i}" for i in range(count)] + [ACCOUNT]:
        try:
            kr.delete_password(SERVICE, name)
        except Exception:
            pass
    return True


def _kc_save(headers: dict) -> None:
    kr = _keyring()
    if not kr:
        raise CredentialError("No system keychain is available.")
    blob = base64.b64encode(zlib.compress(json.dumps(headers).encode(), 9)).decode()
    chunks = [blob[i:i + CHUNK] for i in range(0, len(blob), CHUNK)]
    _kc_delete_all()
    try:
        for i, part in enumerate(chunks):
            kr.set_password(SERVICE, f"{ACCOUNT}#{i}", part)
        kr.set_password(SERVICE, ACCOUNT, json.dumps({"v": 1, "chunks": len(chunks)}))
    except Exception as e:
        _kc_delete_all()
        raise CredentialError(f"Could not write to the system keychain ({type(e).__name__}).") from e


def _kc_load() -> dict | None:
    meta = _kc_get(ACCOUNT)
    if meta is None:
        return None
    try:
        count = int(json.loads(meta)["chunks"])
        blob = "".join(_kc_get(f"{ACCOUNT}#{i}") or "" for i in range(count))
        return json.loads(zlib.decompress(base64.b64decode(blob)))
    except CredentialError:
        raise
    except Exception as e:
        raise CredentialError("The credentials in the keychain are damaged: sign in again.") from e


# ============================================================
# Encrypted file backend
# ============================================================

def _derive(passphrase: str, salt: bytes, params: dict) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    return Scrypt(salt=salt, length=32, n=params["n"], r=params["r"], p=params["p"]) \
        .derive(passphrase.encode("utf-8"))


def _file_save(headers: dict, passphrase: str) -> None:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from .songs import atomic_write_text

    if len(passphrase or "") < MIN_PASSPHRASE:
        raise CredentialError(f"The passphrase must be at least {MIN_PASSPHRASE} characters.")
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    key = _derive(passphrase, salt, _SCRYPT)
    ct = AESGCM(key).encrypt(nonce, json.dumps(headers).encode(), _AAD)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    doc = {"v": 1, "kdf": "scrypt", **_SCRYPT, "salt": b64(salt), "nonce": b64(nonce),
           "data": b64(ct)}
    private_dir()
    atomic_write_text(enc_path(), json.dumps(doc), mode=0o600)


def _file_load(passphrase: str | None) -> dict | None:
    path = enc_path()
    if not path.exists():
        return None
    if os.name == "posix" and path.stat().st_mode & 0o077:
        os.chmod(path, 0o600)
    if not passphrase:
        raise Locked("The credentials are in an encrypted file: enter your passphrase.")
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        salt, nonce, ct = (base64.b64decode(doc[k]) for k in ("salt", "nonce", "data"))
        params = {k: int(doc[k]) for k in ("n", "r", "p")}
        # Never trust the cost settings blindly: absurd values would hang or exhaust memory
        if not (2 ** 14 <= params["n"] <= 2 ** 20 and params["n"] & (params["n"] - 1) == 0
                and 1 <= params["r"] <= 16 and 1 <= params["p"] <= 4):
            raise ValueError("unexpected key derivation settings")
    except Exception as e:
        raise CredentialError(f"{path} is damaged: sign in again.") from e
    try:
        plain = AESGCM(_derive(passphrase, salt, params)).decrypt(nonce, ct, _AAD)
    except InvalidTag:
        raise Locked("Wrong passphrase.") from None
    return json.loads(plain)


# ============================================================
# "Use my browser"
# ============================================================

def browser_choice() -> dict | None:
    """{"browser", "profile", "authuser"} when signing in with a browser, else None."""
    try:
        data = json.loads(browser_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("browser"):
        return None
    return {"browser": str(data["browser"]), "profile": str(data.get("profile") or ""),
            "authuser": str(data.get("authuser") or "0")}


def save_browser(browser: str, profile: str = "", authuser: str = "0") -> str:
    """Remembers which browser to read the sign-in from; deletes any stored copy."""
    from .songs import atomic_write_text
    private_dir()
    atomic_write_text(browser_path(), json.dumps(
        {"v": 1, "browser": browser, "profile": profile or "", "authuser": str(authuser or "0")}),
        mode=0o600)
    _kc_delete_all()
    _remove_file()
    return "browser"


# ============================================================
# Public API
# ============================================================

def stored_in() -> str:
    """'browser', 'keychain', 'file' or '' (not signed in). Does not decrypt anything."""
    if browser_choice():
        return "browser"
    if keychain_available():
        try:
            if _kc_get(ACCOUNT) is not None:
                return "keychain"
        except CredentialError:
            return "keychain"
    if enc_path().exists():
        return "file"
    return ""


def save(headers: dict, store: str = "auto", passphrase: str | None = None) -> str:
    """Stores the (minimized) headers. Returns where: 'keychain' or 'file'."""
    headers = minimize(headers)
    if store == "auto":
        store = "keychain" if keychain_available() else "file"
    if store == "keychain":
        _kc_save(headers)
        _remove_file()
    elif store == "file":
        _file_save(headers, passphrase or "")
        _kc_delete_all()
    else:
        raise CredentialError(f"Unknown store: {store}")
    browser_path().unlink(missing_ok=True)
    return store


def load(passphrase: str | None = None) -> dict:
    """
    Returns the full headers to pass to ytmusicapi. Raises Locked if the
    encrypted file needs a passphrase, CredentialError if not signed in.
    With "use my browser" the cookies are read fresh from the browser.
    """
    choice = browser_choice()
    if choice:
        from .browsers import headers_from_browser
        return full_headers(headers_from_browser(**choice))
    headers = _kc_load() if keychain_available() else None
    if headers is None:
        headers = _file_load(passphrase)
    if headers is None:
        raise CredentialError(f"Not signed in. Run '{C.command()} login' "
                              "or use 'Sign in' in the interface.")
    return full_headers(minimize(headers))


def _remove_file() -> bool:
    return secure_delete(enc_path())


def secure_delete(path: Path) -> bool:
    """Overwrites a file with random bytes, then deletes it."""
    path = Path(path)
    if not path.exists():
        return False
    try:
        # Best effort: on SSDs and copy-on-write filesystems old blocks may survive
        size = path.stat().st_size
        with open(path, "r+b") as f:
            f.write(secrets.token_bytes(size))
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        pass
    path.unlink(missing_ok=True)
    return True


def delete() -> list[str]:
    """Removes the stored credentials everywhere. Returns what was removed."""
    removed = []
    if browser_path().exists():
        browser_path().unlink()
        removed.append("browser")
    if _kc_delete_all():
        removed.append("keychain")
    if _remove_file():
        removed.append("file")
    return removed


def describe(store: str) -> str:
    if store == "browser":
        from .browsers import label
        choice = browser_choice() or {"browser": "browser"}
        return f"{label(choice['browser'])} (read from the browser, nothing stored)"
    if store == "keychain":
        name = keychain_name()
        return f"system keychain ({name})" if name else "system keychain"
    if store == "file":
        return f"encrypted file ({enc_path()})"
    return "not stored"

"""
Signing in with a browser you are already signed in with.

The YouTube cookies are read straight from the browser's own cookie store
(with yt-dlp's cookie reader, which knows where every browser keeps them and
how to decrypt Chromium-based browsers). Only the cookies that
music.youtube.com would receive are kept, in memory, for as long as the
importer runs. Nothing is copied to disk: when the browser refreshes its
session, the importer simply reads the new cookies next time.
"""

from __future__ import annotations

import os
import sys
import urllib.request
from pathlib import Path

from .credentials import CredentialError

BROWSERS = {
    "firefox": "Firefox", "chrome": "Chrome", "chromium": "Chromium", "brave": "Brave",
    "edge": "Edge", "vivaldi": "Vivaldi", "opera": "Opera", "safari": "Safari", "whale": "Whale",
}
YT_URL = "https://music.youtube.com/"


def label(browser: str) -> str:
    return BROWSERS.get(browser, browser.title())


def available() -> bool:
    import importlib.util
    return importlib.util.find_spec("yt_dlp") is not None


def installed() -> list[str]:
    """Browsers that have a profile on this computer (best effort, nothing is read)."""
    try:
        from yt_dlp import cookies as ydl
    except ImportError:
        return []
    found = []
    for name in BROWSERS:
        try:
            if name == "firefox":
                ok = any(any(Path(d).glob("*/cookies.sqlite"))
                         for d in ydl._firefox_browser_dirs() if Path(d).is_dir())
            elif name == "safari":
                ok = sys.platform == "darwin"
            else:
                ok = os.path.isdir(ydl._get_chromium_based_browser_settings(name)["browser_dir"])
        except Exception:
            ok = False
        if ok:
            found.append(name)
    return found


class _Logger:
    """Collects yt-dlp's messages instead of printing them."""

    def __init__(self):
        self.messages: list[str] = []

    def debug(self, msg, *a, **k):
        pass

    info = debug

    def warning(self, msg, *a, **k):
        self.messages.append(str(msg))

    error = warning

    def progress_bar(self):
        return None


def read_cookie_header(browser: str, profile: str | None = None) -> str:
    """The Cookie header the browser would send to music.youtube.com."""
    if browser not in BROWSERS:
        raise CredentialError(f"Unknown browser: {browser}")
    try:
        from yt_dlp.cookies import extract_cookies_from_browser
    except ImportError as e:
        raise CredentialError("yt-dlp is not installed: pip install -r requirements.txt") from e

    logger = _Logger()
    try:
        jar = extract_cookies_from_browser(browser, profile or None, logger)
    except Exception as e:
        from .importer import short
        raise CredentialError(f"Could not read the cookies of {label(browser)}: {short(str(e))}") from e
    request = urllib.request.Request(YT_URL)
    jar.add_cookie_header(request)
    jar.clear()                       # keep nothing but the YouTube cookies
    header = request.get_header("Cookie") or ""

    if "__Secure-3PAPISID=" not in header:
        decrypt_failed = any("decrypt" in m.lower() for m in logger.messages)
        if decrypt_failed:
            raise CredentialError(
                f"{label(browser)}'s cookies are encrypted and could not be decrypted. "
                + ("On Windows, Chrome and Edge protect them from other programs: use Firefox, "
                   "or paste the request headers instead." if sys.platform == "win32"
                   else "Unlock your keyring (KWallet / GNOME Keyring) and try again."))
        raise CredentialError(
            f"You don't seem to be signed in to YouTube in {label(browser)}. Open "
            f"music.youtube.com in {label(browser)}, sign in, then try again.")
    return header


def headers_from_browser(browser: str, profile: str | None = None, authuser: str = "0") -> dict:
    """The minimal sign-in headers, built from the browser's current cookies."""
    from .credentials import minimize
    try:
        from ytmusicapi.constants import USER_AGENT
    except ImportError:
        USER_AGENT = "Mozilla/5.0"
    return minimize({"cookie": read_cookie_header(browser, profile),
                     "x-goog-authuser": str(authuser or "0"), "user-agent": USER_AGENT})

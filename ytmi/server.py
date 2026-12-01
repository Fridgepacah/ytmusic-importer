"""
Local web interface.

A small HTTP server (standard library only) on 127.0.0.1 that serves a
single page (static/) and a JSON API; live updates (log, progress, changed
rows) are pushed with Server-Sent Events.

Security
--------
* Listens on 127.0.0.1 only and checks the Host header (DNS rebinding).
* Access needs a secret. The link printed in the terminal carries a ONE-TIME
  launch token: opening it gives the browser a separate session secret in an
  HttpOnly + SameSite=Strict cookie, then the server prints a fresh link. A
  link that leaked (shell history, process list) is therefore useless.
* API calls must come from the page itself: custom header, Origin and
  Sec-Fetch-Site are checked, so other websites cannot drive the API.
* Strict Content-Security-Policy (no inline scripts, no framing of the page).
* The YouTube sign-in is never sent to the page: the browser only learns
  whether you are signed in and the account name.
"""

from __future__ import annotations

import base64
import binascii
import collections
import http.cookies
import json
import os
import queue
import secrets
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import browsers
from . import constants as C
from . import credentials
from .cli import export_links
from .credentials import CredentialError, Locked
from .importer import AuthError, Importer, StopRequested, find_accounts, redact, short
from .matching import parse_playlist_id, parse_video_id
from .project import Project, new_record
from .songs import (MAX_FILE_SIZE, SONG_FILE_TYPES, SongFile, atomic_write_bytes,
                    atomic_write_text, find_song_files, is_song_file, pick_song_file,
                    pretty_name, project_dir, quiet_log, read_song_file, unique_path)

STATIC = Path(__file__).resolve().parent / "static"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}
COOKIE = "ytmi_session"
JOB_TITLES = {"search": "Search", "add": "Add", "all": "Search and add"}
IDLE_SHUTDOWN = 120          # seconds without open pages (and no job) before exiting
MAX_BODY = 40 * 1024 * 1024       # a Spotify export zip, base64-encoded

CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' https://*.googleusercontent.com https://*.ggpht.com https://i.ytimg.com data:; "
       "frame-src https://www.youtube-nocookie.com; connect-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def settings_path() -> Path:
    return credentials.config_dir() / "gui.json"


def load_settings() -> dict:
    try:
        return json.loads(settings_path().read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_settings(data: dict) -> None:
    try:
        credentials.private_dir()
        atomic_write_text(settings_path(), json.dumps(data, indent=1, ensure_ascii=False), mode=0o600)
    except Exception:
        pass


class ApiError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


# ============================================================
# Events (SSE)
# ============================================================

class Hub:
    def __init__(self):
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()
        self.last_seen = time.monotonic()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=5000)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)
            self.last_seen = time.monotonic()

    @property
    def clients(self) -> int:
        with self._lock:
            return len(self._subs)

    def publish(self, event: str, data) -> None:
        payload = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(payload)
            except queue.Full:
                # slow client: drop its backlog and ask it to reload everything
                try:
                    while True:
                        q.get_nowait()
                except queue.Empty:
                    pass
                q.put_nowait("event: resync\ndata: {}\n\n")


# ============================================================
# Session (state shared by all requests)
# ============================================================

def row_of(rec: dict) -> dict:
    m = rec.get("match") or None
    if m:
        m = {k: m.get(k, "") for k in ("video_id", "title", "artist", "album", "duration", "thumb")}
    return {
        "key": rec["key"], "line": rec["line"], "artist": rec["artist"], "title": rec["title"],
        "verdict": rec["verdict"], "score": rec.get("score"), "match": m,
        "added": bool(rec.get("added")), "error": rec.get("error") or "",
    }


class Session:

    def __init__(self, hub: Hub, list_path=None, auto_sign_in: bool = True):
        self.hub = hub
        self.lock = threading.RLock()
        self.settings = load_settings()
        self.input_path: Path | None = self._initial_list(list_path)
        self.song_file: SongFile | None = None
        self.project: Project | None = None
        self.songs: list[dict] | None = None
        self.song_index: dict[str, dict] = {}
        self.load_warnings: list[str] = []
        self.load_error = ""

        # Sign-in: kept in memory only
        self.auth: dict | None = None
        self.account: dict = {"name": "", "handle": "", "checked": False, "error": ""}
        self._stored: str | None = None       # cache of credentials.stored_in()
        self._passphrase: str | None = None   # memory only: re-signing in reuses it
        self._browsers: list[str] | None = None
        self._export: list | None = None      # playlists of the last Spotify export opened

        self.logs: collections.deque = collections.deque(maxlen=3000)
        self.job: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.job_info: dict = {"running": False}
        self.interactive: Importer | None = None
        self._ilock = threading.Lock()        # one search/lookup at a time while reviewing
        self.reload()
        if auto_sign_in:
            threading.Thread(target=self._auto_sign_in, daemon=True).start()

    def _initial_list(self, given) -> Path | None:
        """The list given on the command line, else the last one used, else the only one here."""
        if given:
            path = Path(given).expanduser().resolve()
            if path.is_dir():
                return pick_song_file(path)[0]
            return path
        remembered = self.settings.get("input")
        if remembered and Path(remembered).is_file():
            return Path(remembered)
        found = pick_song_file(Path.cwd())[0]
        return found.resolve() if found else None

    # ---------------- helpers ----------------

    def log(self, msg: str = "", level: str = "info") -> None:
        entry = {"t": time.time(), "msg": msg, "level": level}
        self.logs.append(entry)
        self.hub.publish("log", entry)

    def running(self) -> bool:
        return self.job is not None and self.job.is_alive()

    def _on_change(self, key: str | None) -> None:
        if key is None:
            self.hub.publish("playlist", self.playlist_info())
            return
        try:
            self.hub.publish("row", self.row(key))
        except KeyError:
            pass

    def persist_settings(self) -> None:
        if self.input_path is None:
            return
        current = str(self.input_path)
        recent = [current] + [p for p in self.settings.get("recent", []) if p != current]
        self.settings.update(input=current, recent=recent[:10])
        self.settings.pop("workdir", None)
        save_settings(self.settings)

    def _busy_check(self) -> None:
        if self.running():
            raise ApiError("busy", "A job is running.", 409)

    # ---------------- loading ----------------

    def reload(self) -> None:
        with self.lock:
            self._busy_check()
            if self.project:
                self.project.listeners.clear()
            self.load_error = ""
            self.load_warnings = []
            self.project = None
            self.songs = None
            self.song_file = None
            if self.input_path is not None:
                try:
                    self.project = Project(project_dir(self.input_path))
                    self.project.listeners.append(self._on_change)
                except Exception as e:
                    self.load_error = f"Cannot read the progress of {self.input_path.name}: {e}"
                if self.input_path.is_file():
                    try:
                        self.song_file = read_song_file(self.input_path, log=quiet_log)
                        self.songs = self.song_file.songs
                        self.load_warnings = self.song_file.warnings
                    except Exception as e:
                        self.load_error = self.load_error or f"Cannot read {self.input_path.name}: {e}"
            self.song_index = {s["key"]: s for s in self.songs or []}
            self.interactive = None
            self.persist_settings()

    def record(self, key: str) -> dict:
        if self.project:
            with self.project.lock:
                if key in self.project.songs:
                    return self.project.get(key)
        song = self.song_index.get(key)
        if song is None:
            raise KeyError(key)
        return new_record(song)

    def row(self, key: str) -> dict:
        if self.project:
            with self.project.lock:
                rec = self.project.songs.get(key)
                if rec is not None:
                    return row_of(rec)
        song = self.song_index.get(key)
        if song is None:
            raise KeyError(key)
        return row_of(new_record(song))

    def rows(self) -> list[dict]:
        if not self.project:
            return []
        with self.project.lock:
            if self.songs is None:
                return [row_of(r) for r in self.project.ordered()]
            return [row_of(self.project.songs.get(s["key"]) or new_record(s)) for s in self.songs]

    def ensure(self, key: str) -> None:
        if not self.project:
            raise ApiError("no_project", "Choose a song list first.")
        song = self.song_index.get(key)
        if song is not None:
            self.project.ensure(song)
        elif key not in self.project.songs:
            raise ApiError("unknown_song", "Unknown song.", 404)

    def playlist_info(self) -> dict:
        pl = dict(self.project.playlist) if self.project else {"id": "", "name": "", "description": ""}
        pl["url"] = C.playlist_url(pl["id"]) if pl.get("id") else ""
        return pl

    def stored_in(self) -> str:
        if self._stored is None:
            try:
                self._stored = credentials.stored_in()
            except CredentialError:
                return ""
        return self._stored

    def installed_browsers(self) -> list[str]:
        if self._browsers is None:
            self._browsers = browsers.installed() if browsers.available() else []
        return self._browsers

    def account_info(self) -> dict:
        stored = self.stored_in()
        return {
            "stored": stored, "where": credentials.describe(stored),
            "signed_in": self.auth is not None, "locked": stored == "file" and self.auth is None,
            "keychain": credentials.keychain_available(),
            "passphrase_known": self._passphrase is not None,
            "browsers": [{"id": b, "label": browsers.label(b)} for b in self.installed_browsers()],
            "min_passphrase": credentials.MIN_PASSPHRASE, **self.account,
        }

    def list_info(self) -> dict:
        path = self.input_path
        if path is None:
            return {"path": "", "name": "", "folder": str(Path.cwd()), "exists": False,
                    "editable": True, "type": "", "default_name": "", "progress": ""}
        f = self.song_file
        return {
            "path": str(path), "name": path.name, "folder": str(path.parent),
            "exists": path.is_file(), "editable": f.editable if f else True,
            "type": SONG_FILE_TYPES.get(path.suffix.lower(), ""),
            "default_name": pretty_name(path), "progress": str(project_dir(path)),
        }

    def state(self) -> dict:
        return {
            "list": self.list_info(),
            "load_error": self.load_error,
            "warnings": self.load_warnings[:200],
            "playlist": self.playlist_info(),
            "account": self.account_info(),
            "rows": self.rows(),
            "job": self.job_info,
            "logs": list(self.logs)[-800:],
            "settings": {
                "privacy": str(self.settings.get("privacy", "private")).lower(),
                "include_review": bool(self.settings.get("include_review", False)),
                "workers": int(self.settings.get("workers", C.SEARCH_WORKERS)),
                "recent": self.settings.get("recent", []),
            },
        }

    # ---------------- configuration ----------------

    def set_config(self, body: dict) -> None:
        value = str(body.get("input") or "").strip()
        if not value:
            raise ApiError("bad_path", "Type the path of a song list.")
        path = Path(value).expanduser().resolve()
        if path.is_dir():
            found, candidates = pick_song_file(path)
            if found is None:
                raise ApiError("choose_list", "Several song lists in that folder: pick one."
                               if candidates else "No song list in that folder.")
            path = found
        elif not path.is_file():
            raise ApiError("bad_path", f"{path} does not exist.")
        elif not is_song_file(path):
            raise ApiError("bad_file", "Not a song list (" + ", ".join(SONG_FILE_TYPES) + ").")
        with self.lock:
            self._busy_check()
            self.input_path = path
            self.reload()

    def song_lists(self, folder: str) -> dict:
        base = Path(folder or (self.input_path.parent if self.input_path else Path.cwd()))
        base = base.expanduser().resolve()
        return {"folder": str(base), "files": [str(p) for p in find_song_files(base)]}

    def set_prefs(self, body: dict) -> None:
        if body.get("privacy") in C.PRIVACY_CHOICES:
            self.settings["privacy"] = body["privacy"]
        if "include_review" in body:
            self.settings["include_review"] = bool(body["include_review"])
        if "workers" in body:
            try:
                self.settings["workers"] = max(1, min(8, int(body["workers"])))
            except (TypeError, ValueError):
                pass
        save_settings(self.settings)

    # ---------------- song list ----------------

    def get_list(self) -> dict:
        info = self.list_info()
        text = ""
        if self.input_path is not None and self.input_path.is_file() and info["editable"]:
            text = self.input_path.read_text(encoding="utf-8-sig", errors="replace")
        return {"path": info["path"] or str(Path.cwd() / "songs.txt"), "text": text,
                "editable": info["editable"], "type": info["type"]}

    def put_list(self, text: str, new: bool = False) -> None:
        with self.lock:
            self._busy_check()
            if self.input_path is None or new:
                folder = self.input_path.parent if self.input_path else Path.cwd()
                self.input_path = unique_path(folder / "songs.txt").resolve()
                self.song_file = None
            elif self.song_file is not None and not self.song_file.editable:
                raise ApiError("read_only", "This kind of file cannot be edited here: "
                               "change it in the program it comes from, then reload.")
            if text and not text.endswith("\n"):
                text += "\n"
            atomic_write_text(self.input_path, text)
            self.reload()

    def upload(self, name: str, data: str) -> None:
        """A file dropped on the page or picked with "Open a file": saved next to the current list."""
        name = Path(name or "songs.txt").name
        if Path(name).suffix.lower() not in SONG_FILE_TYPES:
            raise ApiError("bad_file", "Not a song list (" + ", ".join(SONG_FILE_TYPES) + ").")
        try:
            raw = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError) as e:
            raise ApiError("bad_file", "The file could not be read.") from e
        if len(raw) > MAX_FILE_SIZE:
            raise ApiError("bad_file", "The file is too large for a song list.")
        with self.lock:
            self._busy_check()
            folder = self.input_path.parent if self.input_path else Path.cwd()
            target = (folder / name).resolve()
            if target.exists() and target.read_bytes() != raw:
                target = unique_path(target)        # never overwrite a different file
            atomic_write_bytes(target, raw)
            self.input_path = target
            self.reload()

    # ---------------- Spotify export ----------------

    def convert_preview(self, name: str, data: str) -> dict:
        from .convert import ExportError, read_export_bytes
        try:
            raw = base64.b64decode(data, validate=True)
            self._export = read_export_bytes(raw, Path(name or "export.zip").name)
        except (binascii.Error, ValueError) as e:
            msg = str(e) if isinstance(e, ExportError) else "The file could not be read."
            raise ApiError("bad_export", msg) from e
        return {"playlists": [pl.summary() for pl in self._export]}

    def convert_save(self, indexes: list) -> dict:
        from .convert import write_lists
        if not self._export:
            raise ApiError("no_export", "Open the Spotify export again.")
        try:
            chosen = [self._export[int(i)] for i in indexes]
        except (TypeError, ValueError, IndexError) as e:
            raise ApiError("bad_choice", "Unknown playlist.") from e
        if not chosen:
            raise ApiError("bad_choice", "Choose at least one playlist.")
        with self.lock:
            self._busy_check()
            folder = self.input_path.parent if self.input_path else Path.cwd()
            written = write_lists(chosen, folder)
            if written:
                self.input_path = written[0].resolve()
                self.reload()
                self.persist_settings()
        self._export = None
        return {"written": [str(w) for w in written]}

    # ---------------- song actions ----------------

    def song_detail(self, key: str) -> dict:
        rec = self.record(key)
        alts = list(rec.get("alternatives") or [])
        m = rec.get("match") or {}
        if m.get("video_id") and not any(a.get("video_id") == m["video_id"] for a in alts):
            alts.insert(0, m)
        rec["alternatives"] = alts
        return rec

    def act(self, action: str, keys: list[str], candidate: dict | None = None) -> None:
        if not self.project:
            raise ApiError("no_project", "Choose a song list first.")
        for key in keys:
            self.ensure(key)
            if action == "accept":
                self.project.accept(key)
            elif action == "reject":
                self.project.reject(key)
            elif action == "reset":
                self.project.reset(key)
            elif action == "choose" and isinstance(candidate, dict) \
                    and parse_video_id(str(candidate.get("video_id") or "")):
                allowed = ("video_id", "title", "artist", "album", "duration",
                           "result_type", "thumb", "score")
                clean = {k: candidate.get(k, "") for k in allowed}
                if not isinstance(clean["score"], int) or isinstance(clean["score"], bool):
                    clean["score"] = None
                self.project.choose(key, clean)
            else:
                raise ApiError("bad_action", f"Invalid action: {action}")
        self.project.save()

    def require_auth(self) -> dict:
        if self.auth is not None:
            return self.auth
        if self.stored_in() == "file":
            raise ApiError("locked", "Unlock your sign-in first (enter your passphrase).")
        raise ApiError("not_signed_in", "Sign in to YouTube Music first.")

    def interactive_importer(self) -> Importer:
        """
        The client used while reviewing. Call with self._ilock held: it is
        shared by all requests, and connecting (a network call) must not hold
        the session lock that every other request needs.
        """
        imp = self.interactive
        if imp is None:
            if not self.project:
                raise ApiError("no_project", "Choose a song list first.")
            imp = Importer(self.project, self.require_auth(), log=quiet_log, interval=0)
            try:
                imp.connect(verify=False)
                imp.shared = imp.client()
            except AuthError as e:
                raise ApiError("auth", str(e)) from e
            self.interactive = imp
        return imp

    def custom_search(self, key: str, query: str) -> list[dict]:
        if not query:
            raise ApiError("empty", "Type a query.")
        rec = self.record(key)
        with self._ilock:
            results = self.interactive_importer().search_custom(rec["title"], rec["artist"], query)
        # Keep the new results first, without losing the old ones
        self.ensure(key)
        seen = {r["video_id"] for r in results}
        merged = results + [a for a in rec.get("alternatives") or [] if a.get("video_id") not in seen]
        self.project.set_alternatives(key, merged)
        self.project.save()
        return results

    def lookup(self, key: str, link: str) -> dict:
        video_id = parse_video_id(link)
        if not video_id:
            raise ApiError("bad_link", "No video ID found in that link.")
        with self._ilock:
            candidate = self.interactive_importer().lookup_video(video_id)
        self.act("choose", [key], candidate)
        return candidate

    # ---------------- sign-in ----------------

    def _set_auth(self, auth: dict | None, account: dict | None = None) -> None:
        self.auth = auth
        self.interactive = None
        self._stored = None
        self.account = {"name": "", "handle": "", "checked": False, "error": ""}
        if account is not None:
            self.account.update(account, checked=True)
        self.hub.publish("account", self.account_info())

    def _verify(self, auth: dict, strict: bool = False) -> dict:
        try:
            return Importer(self.project, auth, log=quiet_log).connect(verify=True, strict=strict)
        except (AuthError, RuntimeError) as e:
            raise ApiError("auth", str(e)) from e

    def _auto_sign_in(self) -> None:
        """At start-up: load the sign-in (browser or keychain) and check it."""
        try:
            if self.stored_in() not in ("browser", "keychain"):
                return
            auth = credentials.load()
        except CredentialError as e:
            self.account["error"] = str(e)
            self.hub.publish("account", self.account_info())
            return
        self._set_auth(auth)
        self.check_account(quiet=True)

    def check_account(self, quiet: bool = False) -> dict:
        auth = self.require_auth()
        try:
            info = self._verify(auth)
        except ApiError as e:
            self.account.update(checked=True, error=str(e))
            self.hub.publish("account", self.account_info())
            if quiet:
                return self.account_info()
            raise
        self.account.update(info, checked=True, error="")
        self.hub.publish("account", self.account_info())
        return self.account_info()

    def login_browser(self, browser: str, profile: str = "", authuser: str | None = None) -> dict:
        """
        Signs in with the browser's own sign-in. If the browser is signed in to
        several Google accounts and none was chosen, returns them to choose from.
        """
        if browser not in browsers.BROWSERS:
            raise ApiError("bad_browser", "Unknown browser.")
        with self.lock:
            self._busy_check()
            try:
                base = credentials.full_headers(browsers.headers_from_browser(browser, profile))
                if authuser is None:
                    accounts = find_accounts(base)
                    if len(accounts) > 1:
                        return {"choose": accounts}
                    authuser = accounts[0]["authuser"]
                full = {**base, "x-goog-authuser": str(authuser)}
            except CredentialError as e:
                raise ApiError("browser", str(e)) from e
            except (AuthError, RuntimeError) as e:
                raise ApiError("auth", str(e)) from e
            info = self._verify(full, strict=True)
            credentials.save_browser(browser, profile, str(authuser))
            self._passphrase = None
            self._set_auth(full, info)
            self.log(f"Signed in with {browsers.label(browser)}'s sign-in (nothing stored).", "ok")
            return {"ok": True}

    def login(self, raw: str, passphrase: str = "") -> None:
        with self.lock:
            self._busy_check()
            try:
                headers = credentials.parse_headers(raw)
            except CredentialError as e:
                raise ApiError("bad_headers", str(e)) from e
            raw = ""
            store = "keychain" if credentials.keychain_available() else "file"
            passphrase = passphrase or self._passphrase or ""
            if store == "file" and len(passphrase or "") < credentials.MIN_PASSPHRASE:
                raise ApiError("need_passphrase", "Choose a passphrase of at least "
                               f"{credentials.MIN_PASSPHRASE} characters.")
            full = credentials.full_headers(headers)
            info = self._verify(full, strict=True)
            try:
                credentials.save(headers, store=store, passphrase=passphrase or None)
            except CredentialError as e:
                raise ApiError("store", str(e)) from e
            self._passphrase = passphrase if store == "file" else None
            self._set_auth(full, info)
            self.log(f"Signed in; stored in the {credentials.describe(store)}.", "ok")

    def unlock(self, passphrase: str) -> None:
        try:
            auth = credentials.load(passphrase or None)
        except Locked as e:
            raise ApiError("wrong_passphrase", str(e)) from e
        except CredentialError as e:
            raise ApiError("auth", str(e)) from e
        self._passphrase = passphrase
        self._set_auth(auth)
        self.check_account(quiet=True)

    def logout(self) -> None:
        with self.lock:
            self._busy_check()
            removed = credentials.delete()
            self._passphrase = None
            self._set_auth(None)
            if removed:
                self.log("Signed out: the stored sign-in was deleted.", "ok")

    # ---------------- jobs ----------------

    def start_job(self, body: dict) -> None:
        kind = body.get("kind")
        if kind not in ("search", "add", "all"):
            raise ApiError("bad_action", "Invalid job.")
        with self.lock:
            self._busy_check()
            self.reload()
            if not self.project:
                raise ApiError("no_project", self.load_error or "Choose a song list first.")
            auth = self.require_auth()
            if kind in ("search", "all") and not self.songs:
                raise ApiError("no_songs", "Choose a valid song list first.")

            pl = body.get("playlist") or {}
            existing_id = None
            if kind in ("add", "all") and not self.project.playlist["id"]:
                existing = str(pl.get("existing") or "").strip()
                if existing:
                    existing_id = parse_playlist_id(existing)
                    if not existing_id:
                        raise ApiError("bad_playlist", "Invalid playlist link or ID.")
                elif not str(pl.get("name") or "").strip():
                    raise ApiError("need_name", "Type a name for the new playlist.")

            privacy = pl.get("privacy") if pl.get("privacy") in C.PRIVACY_CHOICES else "private"
            try:
                workers = max(1, min(8, int(body.get("workers") or C.SEARCH_WORKERS)))
            except (TypeError, ValueError):
                workers = C.SEARCH_WORKERS
            params = {
                "include_review": bool(body.get("include_review")),
                "redo": {C.BAD, C.NOT_FOUND} if body.get("redo") else set(),
                "workers": workers,
                "playlist": dict(name=str(pl.get("name") or "").strip() or None,
                                 description=str(pl.get("description") or "").strip(),
                                 privacy=privacy, existing_id=existing_id),
            }
            self.set_prefs({"privacy": privacy, "include_review": params["include_review"],
                            "workers": workers})

            self.stop_event = threading.Event()
            self.job_info = {"running": True, "kind": kind, "phase": "connect",
                             "done": 0, "total": 0, "started": time.time()}
            self.hub.publish("job", self.job_info)
            self.log("")
            self.log(f"===== {JOB_TITLES.get(kind, kind)} =====")
            self.job = threading.Thread(target=self._run_job, args=(kind, params, auth),
                                        name="job", daemon=True)
            self.job.start()

    def _progress(self, done: int, total: int, key=None) -> None:
        self.job_info.update(done=done, total=total)
        self.hub.publish("progress", {"done": done, "total": total,
                                      "phase": self.job_info.get("phase")})

    def _phase(self, phase: str) -> None:
        self.job_info.update(phase=phase, done=0, total=0)
        self.hub.publish("job", self.job_info)

    def _reload_browser_auth(self) -> dict | None:
        """Fresh cookies when signed in with a browser (an expired sign-in fixes itself)."""
        if self.stored_in() != "browser":
            return None
        try:
            fresh = credentials.load()
        except CredentialError:
            return None
        self.auth = fresh
        self.interactive = None
        return fresh

    def _run_job(self, kind: str, params: dict, auth: dict) -> None:
        project = self.project
        importer = Importer(project, auth, log=self.log, progress=self._progress,
                            stop_event=self.stop_event, workers=params["workers"])
        songs = self.songs
        result, error, code = "ok", "", ""

        def steps():
            if kind in ("search", "all"):
                self._phase("search")
                importer.search(songs, redo=params["redo"])
            if kind in ("add", "all"):
                importer.ensure_playlist(**params["playlist"])
                self._phase("add")
                importer.add(include_review=params["include_review"], songs=songs)

        try:
            def connect():
                info = importer.connect()
                self.account.update(info, checked=True, error="")
                self.hub.publish("account", self.account_info())
                if kind == "all":
                    importer.ensure_playlist(**params["playlist"])
            importer.run_refreshing(connect, self._reload_browser_auth)
            importer.run_refreshing(steps, self._reload_browser_auth)
        except StopRequested:
            result = "stopped"
            self.log("Stopped by the user.", "warn")
        except AuthError as e:
            result, error, code = "error", f"Your YouTube Music sign-in stopped working: {e}", "auth"
            self.account.update(error=str(e))
            self.hub.publish("account", self.account_info())
            self.log(error, "error")
        except Exception as e:
            result, error = "error", str(e)
            self.log(traceback.format_exc(), "error")
        finally:
            try:
                project.save()
            except Exception as e:
                self.log(f"Could not save: {e}", "error")
        rows = self.rows()
        doubtful = sum(1 for r in rows if r["verdict"] in C.NEEDS_REVIEW and not r["added"])
        self.job_info = {"running": False, "kind": kind, "result": result, "error": error,
                         "code": code, "doubtful": doubtful, "finished": time.time()}
        self.hub.publish("job", self.job_info)

    def stop_job(self) -> None:
        self.stop_event.set()

    def export(self) -> str:
        if not self.project:
            raise ApiError("no_project", "Choose a song list first.")
        return str(export_links(self.project, self.songs, log=self.log))

    def open_folder(self) -> None:
        folder = self.input_path.parent if self.input_path else Path.cwd()
        webbrowser.open(folder.as_uri())


def complete_path(text: str, dirs_only: bool) -> list[str]:
    """Suggestions for the path fields."""
    text = os.path.expanduser(text or "")
    if not text:
        return []
    base, prefix = (text, "") if text.endswith(os.sep) else os.path.split(text)
    try:
        entries = sorted(os.scandir(base or "."), key=lambda e: e.name.lower())
    except OSError:
        return []
    out = []
    for e in entries:
        if e.name.startswith(".") and not prefix.startswith("."):
            continue
        if not e.name.lower().startswith(prefix.lower()):
            continue
        try:
            is_dir = e.is_dir()
        except OSError:
            continue
        if not is_dir and (dirs_only or not is_song_file(Path(e.name))):
            continue
        out.append(os.path.join(base, e.name) + (os.sep if is_dir else ""))
        if len(out) >= 40:
            break
    return out


# ============================================================
# HTTP
# ============================================================

class Access:
    """One-time launch tokens and the browser session secret."""

    def __init__(self, port: int):
        self.port = port
        self.session_secret = secrets.token_urlsafe(32)
        self._launch = ""
        self._lock = threading.Lock()

    def new_link(self) -> str:
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._launch = token          # only the newest link is valid
        return f"http://127.0.0.1:{self.port}/?t={token}"

    def redeem(self, token: str) -> bool:
        with self._lock:
            if self._launch and secrets.compare_digest(self._launch, token):
                self._launch = ""
                return True
        return False


class Handler(BaseHTTPRequestHandler):
    server_version = "ytmi"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # set by make_server()
    session: Session
    hub: Hub
    access: Access
    allowed_hosts: set[str]
    announce = staticmethod(lambda link: None)

    def log_message(self, fmt, *args):  # quiet
        pass

    # ---------------- helpers ----------------

    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, data, status: int = 200):
        self._send(status, json.dumps(data, ensure_ascii=False).encode(),
                   "application/json; charset=utf-8")

    def _read_body(self) -> None:
        """Always reads the body: if it stays in the socket it breaks the next request."""
        self._raw: bytes | None = b""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self.close_connection = True
            self._raw = None
            return
        if length:
            self._raw = self.rfile.read(length)

    def body(self) -> dict:
        if self._raw is None:
            raise ApiError("too_large", "Request too large.", 413)
        try:
            data = json.loads(self._raw or b"{}")
        except ValueError as e:
            raise ApiError("bad_json", "Invalid JSON.") from e
        if not isinstance(data, dict):
            raise ApiError("bad_json", "Invalid JSON.")
        return data

    def _host_ok(self) -> bool:
        return (self.headers.get("Host") or "") in self.allowed_hosts

    def _session_ok(self) -> bool:
        cookies = http.cookies.SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie") or "")
        except http.cookies.CookieError:
            return False
        got = cookies.get(COOKIE)
        return bool(got) and secrets.compare_digest(got.value, self.access.session_secret)

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if origin and origin not in {f"http://{h}" for h in self.allowed_hosts}:
            return False
        site = self.headers.get("Sec-Fetch-Site")
        return site in (None, "same-origin", "none")

    # ---------------- routing ----------------

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _refuse(self, send) -> None:
        """Answers without reading the body: the connection is closed afterwards."""
        self.close_connection = True
        try:
            send()
        except (BrokenPipeError, ConnectionResetError):
            pass                     # the other side already gave up

    def _dispatch(self, method: str):
        # Every check comes before the body is read, so a request from another
        # website can't make the importer load megabytes it will then refuse.
        if not self._host_ok():
            return self._refuse(lambda: self._send(403, b"Forbidden", "text/plain"))
        url = urlparse(self.path)
        path, query = url.path, parse_qs(url.query)

        if method == "GET" and path in STATIC_FILES:
            self._read_body()
            return self._static(path, query)
        if not path.startswith("/api/"):
            return self._refuse(lambda: self._send(404, b"Not found", "text/plain"))
        if not self._session_ok():
            return self._refuse(lambda: self.json({
                "error": "unauthorized",
                "message": "Session expired: open the newest link printed in the terminal."}, 401))
        if not self._same_origin() or (method != "GET"
                                       and self.headers.get("X-Requested-With") != "ytmi"):
            return self._refuse(lambda: self.json({"error": "forbidden", "message": "Request refused."}, 403))
        self._read_body()

        try:
            if path == "/api/events" and method == "GET":
                return self._events()
            result = self._api(method, path, query)
            self.json(result if result is not None else {"ok": True})
        except ApiError as e:
            self.json({"error": e.code, "message": str(e)}, e.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            print(redact(traceback.format_exc()), flush=True)
            self.json({"error": "internal", "message": short(str(e))}, 500)

    def _static(self, path: str, query: dict):
        name, ctype = STATIC_FILES[path]
        if path == "/":
            given = (query.get("t") or [""])[0]
            if given:
                if self.access.redeem(given):
                    cookie = f"{COOKIE}={self.access.session_secret}; Path=/; HttpOnly; SameSite=Strict"
                    self.announce(self.access.new_link())
                    return self._redirect("/", {"Set-Cookie": cookie})
                if self._session_ok():       # already has a session: just drop the token
                    return self._redirect("/")
                return self._send(403, b"This link was already used. Use the newest link "
                                       b"printed in the terminal.", "text/plain; charset=utf-8")
            if not self._session_ok():
                return self._send(401, f"Open the link printed in the terminal "
                                       f"({C.command()} gui).".encode(), "text/plain; charset=utf-8")
            extra = {"Content-Security-Policy": CSP}
        else:
            extra = None
        self._send(200, (STATIC / name).read_bytes(), ctype, extra)

    def _redirect(self, location: str, extra: dict | None = None):
        self._send(303, b"", "text/plain", {"Location": location, **(extra or {})})

    def _events(self):
        q = self.hub.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(b"event: hello\ndata: {}\n\n")
            self.wfile.flush()
            while True:
                try:
                    parts = [q.get(timeout=15)]
                    # bundle what is already queued into one write
                    while len(parts) < 200:
                        try:
                            parts.append(q.get_nowait())
                        except queue.Empty:
                            break
                    self.wfile.write("".join(parts).encode())
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.hub.unsubscribe(q)
            self.close_connection = True

    def _api(self, method: str, path: str, query: dict):
        s = self.session

        def q1(name):
            return (query.get(name) or [""])[0]

        if method == "GET":
            if path == "/api/state":
                return s.state()
            if path == "/api/song":
                try:
                    return s.song_detail(q1("key"))
                except KeyError:
                    raise ApiError("unknown_song", "Unknown song.", 404) from None
            if path == "/api/list":
                return s.get_list()
            if path == "/api/complete":
                return {"items": complete_path(q1("path"), q1("dirs") == "1")}
            if path == "/api/lists":
                return s.song_lists(q1("folder"))
            raise ApiError("not_found", "Not found.", 404)

        body = self.body()

        def text(name):
            return str(body.get(name) or "")

        if path == "/api/config":
            s.set_config(body)
            return s.state()
        if path == "/api/prefs":
            return s.set_prefs(body)
        if path == "/api/reload":
            s.reload()
            return s.state()
        if path == "/api/list":
            s.put_list(text("text"), new=bool(body.get("new")))
            return s.state()
        if path == "/api/upload":
            s.upload(text("name"), text("data"))
            return s.state()
        if path == "/api/job":
            return s.start_job(body)
        if path == "/api/stop":
            return s.stop_job()
        if path == "/api/action":
            keys = [k for k in body.get("keys") or [] if isinstance(k, str)]
            return s.act(text("action"), keys, body.get("candidate"))
        if path == "/api/search":
            try:
                return {"results": s.custom_search(text("key"), text("query").strip())}
            except KeyError:
                raise ApiError("unknown_song", "Unknown song.", 404) from None
        if path == "/api/lookup":
            try:
                return {"candidate": s.lookup(text("key"), text("link"))}
            except KeyError:
                raise ApiError("unknown_song", "Unknown song.", 404) from None
        if path == "/api/login":
            s.login(text("headers"), text("passphrase"))
            return s.state()
        if path == "/api/convert/preview":
            return s.convert_preview(text("name"), text("data"))
        if path == "/api/convert/save":
            written = s.convert_save(body.get("indexes") or [])
            return {**s.state(), **written}
        if path == "/api/login/browser":
            account = body.get("authuser")
            result = s.login_browser(text("browser"), text("profile"),
                                     None if account is None else str(account))
            return result if "choose" in result else s.state()
        if path == "/api/unlock":
            s.unlock(text("passphrase"))
            return s.account_info()
        if path == "/api/logout":
            s.logout()
            return s.account_info()
        if path == "/api/account/check":
            return s.check_account()
        if path == "/api/export":
            return {"path": s.export()}
        if path == "/api/open-folder":
            return s.open_folder()
        raise ApiError("not_found", "Not found.", 404)


def _idle_watch(hub: Hub, session: Session, httpd: ThreadingHTTPServer) -> None:
    """Shuts the server down when no page has been open for a while (and no job runs)."""
    seen_client = False
    while True:
        time.sleep(5)
        if hub.clients:
            seen_client = True
            continue
        if not seen_client or session.running():
            continue
        if time.monotonic() - hub.last_seen > IDLE_SHUTDOWN:
            print("No page open for a while: shutting down.", flush=True)
            httpd.shutdown()
            return


def make_server(session: Session, hub: Hub, port: int) -> tuple[ThreadingHTTPServer, Access]:
    httpd = None
    for candidate in (port, 0):
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", candidate), Handler)
            break
        except OSError:
            continue
    if httpd is None:
        raise OSError("Cannot start the local server.")
    httpd.daemon_threads = True
    real_port = httpd.server_address[1]
    access = Access(real_port)
    Handler.session, Handler.hub, Handler.access = session, hub, access
    Handler.allowed_hosts = {f"127.0.0.1:{real_port}", f"localhost:{real_port}"}
    return httpd, access


def serve(list_arg=None, port: int = 8765, open_browser: bool = True) -> int:
    hub = Hub()
    session = Session(hub, list_path=list_arg)
    try:
        httpd, access = make_server(session, hub, port)
    except OSError as e:
        print(e)
        return 1

    def announce(link: str) -> None:
        print(f"  Link for another browser (single use): {link}", flush=True)

    Handler.announce = staticmethod(announce)
    url = access.new_link()
    print("YouTube Music Importer")
    print(f"  Interface (single-use link): {url}")
    print("  Press Ctrl+C to quit.", flush=True)
    if open_browser:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    threading.Thread(target=_idle_watch, args=(hub, session, httpd), daemon=True).start()

    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print()
    finally:
        session.stop_event.set()
        if session.job:
            session.job.join(timeout=10)
        if session.project:
            try:
                session.project.save()
            except Exception:
                pass
        session.auth = None
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(serve())

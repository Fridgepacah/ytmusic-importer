"""Searching (in parallel, rate limited) and adding songs to a playlist."""

from __future__ import annotations

import json
import re
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Callable

from . import constants as C
from .constants import (label, ADDABLE, BAD, ERROR, GOOD, NOT_FOUND, PENDING, REVIEW, SAFE,
                        playlist_url, watch_url)
from .matching import normalize, rank
from .project import Project
from .songs import LogFn, print_log

try:
    from ytmusicapi import YTMusic
except ImportError:  # reported by Importer.connect()
    YTMusic = None

ProgressFn = Callable[[int, int, "str | None"], None]


class StopRequested(Exception):
    """The user asked to stop."""


class AuthError(Exception):
    """Not signed in, or YouTube Music rejected the sign-in."""


def is_auth_error(error: Exception) -> bool:
    text = str(error).lower()
    return any(t in text for t in (
        "401", "403", "unauthorized", "not logged in", "sign in", "login required",
        "authentication", "__secure-3papisid",
    ))


def is_throttle_error(error: Exception) -> bool:
    text = str(error).lower()
    return "429" in text or "too many requests" in text or "rate limit" in text


# Anything that looks like a cookie or an auth header is redacted from logs.
_SECRET_RES = [
    re.compile(r"((?:cookie|authorization)[\"']?\s*[:=]\s*)[^\n\"'}]+", re.IGNORECASE),
    re.compile(r"\b((?:__Secure-\w+|SAPISID|APISID|HSID|SSID|SID|LOGIN_INFO)=)[^\s;,\"']+"),
]


def redact(text: str) -> str:
    for pattern in _SECRET_RES:
        text = pattern.sub(r"\1[redacted]", text)
    return text


def short(obj, limit: int = 200) -> str:
    """One-line, length-limited text for logs, with anything cookie-like redacted."""
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, default=str)
    text = redact(text.replace("\n", " "))
    return text if len(text) <= limit else text[:limit] + "…"


class RateLimiter:
    """
    Spaces the requests of ALL threads at least `interval` seconds apart.
    On HTTP 429 it slows down by itself, then slowly returns to normal speed.
    """

    def __init__(self, interval: float, wait_fn: Callable[[float], None]):
        self.base = max(0.0, interval)
        self.interval = self.base
        self._next = 0.0
        self._lock = threading.Lock()
        self._wait = wait_fn

    def acquire(self) -> None:
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next)
            self._next = slot + self.interval
        if slot > now:
            self._wait(slot - now)

    def success(self) -> None:
        with self._lock:
            self.interval = max(self.base, self.interval * 0.9)

    def throttled(self) -> float:
        with self._lock:
            self.interval = min(C.MAX_REQUEST_INTERVAL, max(1.0, self.interval * 2))
            self._next = time.monotonic() + self.interval * 2
            return self.interval


class Importer:

    def __init__(self, project: Project | None, auth: dict | None,
                 log: LogFn | None = None,
                 progress: ProgressFn | None = None,
                 stop_event: threading.Event | None = None,
                 workers: int | None = None,
                 interval: float | None = None):
        """auth: the sign-in headers from credentials.load() (kept in memory only)."""
        self.project = project
        self._auth = dict(auth) if auth else None
        self.log = log or print_log
        self.progress = progress or (lambda done, total, key=None: None)
        self.stop_event = stop_event or threading.Event()
        self.workers = max(1, workers or C.SEARCH_WORKERS)
        self._halt = threading.Event()      # fatal error in another thread
        self._local = threading.local()
        self._auth_gen = 0                  # bumped by set_auth(): threads rebuild their client
        self.shared = None                  # one client for every thread (callers serialize)
        self.limiter = RateLimiter(C.REQUEST_INTERVAL if interval is None else interval, self.sleep)
        self.account: dict = {}

    # ---------------- helpers ----------------

    def _stopping(self) -> bool:
        return self.stop_event.is_set() or self._halt.is_set()

    def sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while True:
            if self._stopping():
                raise StopRequested()
            left = end - time.monotonic()
            if left <= 0:
                return
            self.stop_event.wait(min(left, 0.25))

    def check_stop(self) -> None:
        if self._stopping():
            raise StopRequested()

    # ---------------- connection ----------------

    def _new_client(self):
        if YTMusic is None:
            raise RuntimeError("ytmusicapi is not installed: pip install -r requirements.txt")
        if not self._auth:
            raise AuthError("Not signed in.")
        try:
            return YTMusic(auth=dict(self._auth))
        except Exception as e:
            raise AuthError(f"The stored sign-in is not valid ({short(str(e), 120)}). "
                            "Sign in again.") from e

    def client(self):
        """One YTMusic client per thread (a requests.Session is not thread-safe)."""
        if self.shared is not None:
            return self.shared
        yt = getattr(self._local, "yt", None)
        if yt is None or getattr(self._local, "gen", -1) != self._auth_gen:
            yt = self._local.yt = self._new_client()
            self._local.gen = self._auth_gen
        return yt

    def set_auth(self, auth: dict) -> None:
        """Switches to a fresh sign-in (e.g. cookies read again from the browser)."""
        self._auth = dict(auth)
        self._auth_gen += 1
        self._halt.clear()

    def run_refreshing(self, steps: Callable[[], None],
                       reload_auth: Callable[[], dict | None] | None = None) -> None:
        """
        Runs steps(). If YouTube Music rejects the sign-in and reload_auth gives
        a different one (the browser has refreshed its cookies), switches to it
        and runs steps() again: finished work is saved, so it simply resumes.
        """
        try:
            steps()
        except AuthError:
            fresh = reload_auth() if reload_auth else None
            if not fresh or fresh.get("cookie") == (self._auth or {}).get("cookie"):
                raise
            self.log("The sign-in had expired: continuing with the browser's current sign-in.",
                     level="warn")
            self.set_auth(fresh)
            self.connect()
            steps()

    def connect(self, verify: bool = True, strict: bool = False) -> dict:
        """
        Creates the client; with verify=True checks the sign-in and reads the
        account name. strict=True (used when signing in) only accepts a sign-in
        that YouTube Music recognises as an account.
        """
        yt = self._local.yt = self._new_client()
        self._local.gen = self._auth_gen
        if not verify:
            return {}
        not_recognised = ("YouTube Music did not recognise this sign-in. Copy the headers again "
                          "from music.youtube.com while you are signed in.")
        try:
            info = yt.get_account_info() or {}
            self.account = {"name": info.get("accountName") or "",
                            "handle": info.get("channelHandle") or ""}
            if strict and not (self.account["name"] or self.account["handle"]):
                raise AuthError(not_recognised)
        except AuthError:
            raise
        except Exception as e:
            if is_auth_error(e):
                raise AuthError("YouTube Music rejected the sign-in "
                                f"({short(str(e), 120)}). Sign in again.") from e
            if strict:
                raise AuthError(not_recognised) from e
            # account_menu parsing breaks sometimes: fall back to a library call
            try:
                yt.get_library_playlists(limit=1)
            except Exception as e2:
                if is_auth_error(e2):
                    raise AuthError("YouTube Music rejected the sign-in "
                                    f"({short(str(e2), 120)}). Sign in again.") from e2
                self.log(f"Warning: could not verify the account ({short(str(e2), 120)}), "
                         "continuing anyway.", level="warn")
            self.account = {"name": "", "handle": ""}
        who = self.account.get("name") or "your account"
        if self.account.get("handle"):
            who += f" ({self.account['handle']})"
        self.log(f"Signed in as {who}", level="ok")
        return self.account

    # ---------------- searching ----------------

    def _query(self, query: str) -> list[dict]:
        self.limiter.acquire()
        try:
            results = self.client().search(query, filter="songs", limit=C.SEARCH_LIMIT,
                                           ignore_spelling=False) or []
        except Exception as e:
            if is_throttle_error(e):
                new = self.limiter.throttled()
                self.log(f"       YouTube asks to slow down: pause between requests is now "
                         f"{new:.1f}s", level="warn")
            raise
        self.limiter.success()
        return results

    def find_candidates(self, title: str, artist: str, query: str | None = None) -> list[dict]:
        """
        Searches the song and returns the candidates sorted by score (best
        first). Extra queries are only made when needed.
        """
        if query:
            queries = [query]
        else:
            queries = [f"{artist} {title}", f"{title} {artist}"]
            cleaned = f"{normalize(artist)} {normalize(title)}".strip()
            if cleaned and cleaned != normalize(queries[0]):
                queries.append(cleaned)

        pool: dict[str, dict] = {}
        ranked: list[dict] = []
        for q in queries:
            self.check_stop()
            for result in self._query(q):
                vid = result.get("videoId")
                if vid and vid not in pool:
                    pool[vid] = result
            ranked = rank(title, artist, pool.values())
            if ranked and ranked[0]["score"] >= C.SCORE_GOOD:
                break
        return ranked

    def find_with_retry(self, title: str, artist: str) -> list[dict]:
        attempts = len(C.RETRY_DELAYS) + 1
        last_error: Exception | None = None

        for attempt in range(attempts):
            self.check_stop()
            try:
                return self.find_candidates(title, artist)
            except StopRequested:
                raise
            except Exception as e:
                if is_auth_error(e):
                    raise AuthError(f"The sign-in was rejected while searching: "
                                    f"{short(str(e), 120)}") from e
                last_error = e
                self.log(f"       {artist} - {title}: error (attempt {attempt + 1}/{attempts}): "
                         f"{short(str(e), 150)}", level="warn")
                if attempt < attempts - 1:
                    self.sleep(C.RETRY_DELAYS[attempt])

        assert last_error is not None
        raise last_error

    def _report(self, title: str, artist: str, position: int, total: int, verdict: str,
                candidates: list[dict]) -> None:
        head = f"[{position}/{total}] {artist} - {title}"
        if verdict == NOT_FOUND:
            self.log(f"{head}\n    -> not found", level="bad")
            return
        best = candidates[0]
        level = {SAFE: "ok", GOOD: "ok", REVIEW: "warn"}.get(verdict, "bad")
        self.log(f"{head}\n    -> {best['title']} - {best['artist']}   "
                 f"score={best['score']} [{verdict}]  {watch_url(best['video_id'])}", level=level)

    def search(self, songs: list[dict], redo: set[str] | None = None) -> Counter:
        """
        Searches every song not searched yet (and those in ERROR), running
        `self.workers` searches in parallel.
        redo: verdicts to search again (e.g. {"BAD", "NOT_FOUND"}).
        """
        redo = set(redo or ())
        records = self.project.sync(songs)
        self.project.save()

        todo = [(r["key"], r["title"], r["artist"]) for r in records
                if not r["added"] and (r["verdict"] in (PENDING, ERROR) or r["verdict"] in redo)]
        total = len(records)
        done = total - len(todo)
        counts: Counter = Counter()

        self.log(f"Songs in the list: {total} — already searched: {done} — "
                 f"to search: {len(todo)}  ({self.workers} in parallel)")
        self.progress(done, total, None)
        if not todo:
            return counts

        self._halt.clear()
        fatal: BaseException | None = None
        stopped = False
        queue = iter(todo)
        running: dict[Future, tuple[str, str, str]] = {}

        def submit_next(pool) -> bool:
            if self._stopping():
                return False
            item = next(queue, None)
            if item is None:
                return False
            running[pool.submit(self.find_with_retry, item[1], item[2])] = item
            return True

        # Only `workers` searches are queued at a time: Stop is immediate and
        # the search order follows the list.
        with ThreadPoolExecutor(self.workers, thread_name_prefix="search") as pool:
            try:
                for _ in range(self.workers):
                    submit_next(pool)
                while running:
                    finished, _ = wait(list(running), return_when=FIRST_COMPLETED)
                    for fut in finished:
                        key, title, artist = running.pop(fut)
                        try:
                            candidates = fut.result()
                        except StopRequested:
                            stopped = True
                            continue
                        except AuthError as e:
                            fatal = fatal or e
                            self._halt.set()
                            continue
                        except Exception as e:
                            self.project.set_error(key, short(str(e), 300))
                            done += 1
                            counts[ERROR] += 1
                            self.log(f"[{done}/{total}] {artist} - {title}\n"
                                     f"    -> failed: {short(str(e))}", level="error")
                        else:
                            verdict = self.project.set_search_result(key, candidates)
                            done += 1
                            counts[verdict] += 1
                            self._report(title, artist, done, total, verdict, candidates)
                        self.project.save(force=False)
                        self.progress(done, total, key)
                        submit_next(pool)
            except BaseException:
                # Ctrl+C etc.: also stop the threads that are still running
                self._halt.set()
                raise

        self.project.save()
        if fatal:
            raise fatal
        if stopped or self.stop_event.is_set():
            raise StopRequested()

        self.log("")
        self.log("=" * 60)
        self.log("Search finished")
        self.log("=" * 60)
        for verdict in (SAFE, GOOD, REVIEW, BAD, NOT_FOUND, ERROR):
            self.log(f"{label(verdict) + ':':<12}{counts[verdict]}")
        self.log(f"Results saved in: {self.project.results_path}")
        return counts

    def search_custom(self, title: str, artist: str, query: str) -> list[dict]:
        """Search with a hand-written query (used while reviewing)."""
        return self.find_candidates(title, artist, query=query)

    def lookup_video(self, video_id: str) -> dict:
        """Details of a video ID pasted by hand (best effort)."""
        candidate = {"video_id": video_id, "title": "(pasted by hand)", "artist": "",
                     "album": "", "duration": "", "thumb": "", "result_type": "manual",
                     "score": None}
        try:
            details = (self.client().get_song(video_id) or {}).get("videoDetails") or {}
            candidate["title"] = details.get("title") or candidate["title"]
            candidate["artist"] = details.get("author") or ""
            secs = int(details.get("lengthSeconds") or 0)
            if secs:
                candidate["duration"] = f"{secs // 60}:{secs % 60:02d}"
            thumbs = (details.get("thumbnail") or {}).get("thumbnails") or []
            if thumbs:
                candidate["thumb"] = thumbs[0].get("url", "")
        except Exception:
            pass
        return candidate

    # ---------------- playlist ----------------

    def ensure_playlist(self, name: str | None = None, description: str = "",
                        privacy: str = "private", existing_id: str | None = None,
                        ask: Callable[[], tuple[str, str]] | None = None) -> str:
        pl = self.project.playlist

        if existing_id:
            if pl["id"] and pl["id"] != existing_id:
                raise RuntimeError(
                    f"This song list is already linked to the playlist {pl['name']!r} ({pl['id']}). "
                    "Use another song list file to import into a different playlist.")
            if not pl["id"]:
                title = name or "(existing playlist)"
                try:
                    title = self.client().get_playlist(existing_id, limit=1).get("title") or title
                except Exception:
                    pass
                self.project.set_playlist(existing_id, title, description)
                self.project.save()
                self.log(f"Using the existing playlist {title!r}: {playlist_url(existing_id)}")
                return existing_id

        if pl["id"]:
            if not pl["name"]:
                raise RuntimeError("The state file has a playlist ID but no name. "
                                   "Not touching anything, to be safe.")
            self.log(f"Playlist already set: {pl['name']!r}  {playlist_url(pl['id'])}")
            return pl["id"]

        if not name:
            if ask is None:
                raise RuntimeError("A playlist name is needed (--name).")
            name, description = ask()

        self.log(f"Creating playlist {name!r} ({privacy})...")
        playlist_id = self.client().create_playlist(name, description or "", privacy_status=privacy.upper())
        if not isinstance(playlist_id, str):
            raise RuntimeError(f"Could not create the playlist: {short(playlist_id)}")

        self.project.set_playlist(playlist_id, name, description or "")
        self.project.save()
        self.log(f"Playlist created: {playlist_url(playlist_id)}", level="ok")
        return playlist_id

    def remote_video_ids(self, playlist_id: str) -> set[str]:
        """Songs already in the playlist (when YouTube answers properly)."""
        try:
            data = self.client().get_playlist(playlist_id, limit=None)
            ids = {t.get("videoId") for t in data.get("tracks") or [] if t.get("videoId")}
            self.log(f"Songs already in the playlist: {len(ids)}")
            return ids
        except Exception as e:
            # Some YouTube Music answers break ytmusicapi's parser: in that
            # case we rely on the local state only.
            self.log(f"Could not read the playlist back ({short(str(e), 80)}): "
                     "relying on the local state.", level="warn")
            return set()

    def _add_videos(self, playlist_id: str, video_ids: list[str]) -> tuple[bool, str]:
        try:
            response = self.client().add_playlist_items(playlist_id, video_ids, duplicates=False)
        except Exception as e:
            if is_auth_error(e):
                raise AuthError(short(str(e))) from e
            return False, short(str(e))

        # ytmusicapi does NOT raise when YouTube refuses the change: the
        # status of the response has to be checked.
        if isinstance(response, dict) and "SUCCEEDED" in str(response.get("status", "")):
            return True, ""
        return False, short(response)

    def add(self, include_review: bool = False, songs: list[dict] | None = None) -> Counter:
        playlist_id = self.project.playlist["id"]
        if not playlist_id:
            raise RuntimeError("No playlist configured.")

        allowed = set(ADDABLE)
        if include_review:
            allowed.add(REVIEW)

        records = self.project.snapshot(songs)
        if not any(r["verdict"] != PENDING for r in records):
            raise RuntimeError("No results yet: run the search first.")

        todo = [r for r in records if not r["added"] and r["verdict"] in allowed
                and (r.get("match") or {}).get("video_id")]
        counts: Counter = Counter()

        self.log("")
        self.log(f"To add: {len(todo)}  (verdicts: {', '.join(sorted(allowed))})")
        if not todo:
            self.log("Nothing to add.")
            return counts

        existing = self.remote_video_ids(playlist_id)

        # videoId -> records (two lines can point to the same track)
        groups: dict[str, list[dict]] = {}
        for r in todo:
            vid = r["match"]["video_id"]
            if vid in existing:
                self.project.mark_added(r["key"])
                counts["already"] += 1
                continue
            groups.setdefault(vid, []).append(r)

        if counts["already"]:
            self.log(f"Already in the playlist (skipped): {counts['already']}")
            self.project.save()

        video_ids = list(groups)
        total = len(video_ids)
        done = 0
        self.progress(0, total, None)

        def mark(vid):
            for r in groups[vid]:
                self.project.mark_added(r["key"])

        try:
            for start in range(0, total, C.ADD_BATCH_SIZE):
                self.check_stop()
                chunk = video_ids[start:start + C.ADD_BATCH_SIZE]
                ok, _ = self._add_videos(playlist_id, chunk)

                if ok:
                    for vid in chunk:
                        mark(vid)
                        done += 1
                        r = groups[vid][0]
                        self.log(f"[{done}/{total}] {r['artist']} - {r['title']}  OK", level="ok")
                    counts["added"] += len(chunk)
                else:
                    # One bad track makes the whole batch fail: retry one by one.
                    for vid in chunk:
                        self.check_stop()
                        r = groups[vid][0]
                        done += 1
                        ok_one, message = self._add_videos(playlist_id, [vid])
                        if ok_one:
                            mark(vid)
                            counts["added"] += 1
                            self.log(f"[{done}/{total}] {r['artist']} - {r['title']}  OK", level="ok")
                        else:
                            if "STATUS_FAILED" in message:
                                message += " (probably already in the playlist)"
                            counts["failed"] += 1
                            self.log(f"[{done}/{total}] {r['artist']} - {r['title']}  "
                                     f"failed: {message}", level="error")
                        self.progress(done, total, r["key"])
                        self.sleep(C.ADD_DELAY)

                self.project.save(force=False)
                self.progress(done, total, None)
                if start + C.ADD_BATCH_SIZE < total:
                    self.sleep(C.ADD_DELAY)
        finally:
            self.project.save()

        self.log("")
        self.log("=" * 60)
        self.log("Adding finished")
        self.log("=" * 60)
        self.log(f"Added:  {counts['added']}")
        self.log(f"Failed: {counts['failed']}")
        self.log(f"Playlist: {playlist_url(playlist_id)}")
        return counts


def find_accounts(auth: dict, limit: int = 6) -> list[dict]:
    """
    The Google accounts a browser session is signed in to (x-goog-authuser
    0, 1, 2...). Stops at the first index that fails or repeats an account.
    """
    accounts: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for index in range(limit):
        probe = Importer(None, {**auth, "x-goog-authuser": str(index)}, log=lambda *a, **k: None)
        try:
            info = probe.connect(verify=True, strict=True)
        except AuthError:
            if index == 0:
                raise
            break
        ident = (info.get("name", ""), info.get("handle", ""))
        if ident in seen:
            break
        seen.add(ident)
        accounts.append({"authuser": str(index), **info})
    return accounts

"""State of one import (state.json + results.csv in the list's .ytmusic folder)."""

from __future__ import annotations

import copy
import csv
import io
import json
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Callable

from .constants import (ERROR, MANUAL, MAX_ALTERNATIVES, NOT_FOUND, PENDING,
                        RESULTS_FILE, SAVE_INTERVAL, SKIPPED, STATE_FILE, watch_url)
from .matching import classify_score
from .songs import atomic_write_text, csv_safe

STATE_VERSION = 3

CSV_FIELDS = [
    "index", "line", "title", "artist", "status", "score",
    "classification", "matched_title", "matched_artist",
    "video_id", "url", "added",
]


def new_record(song: dict) -> dict:
    return {
        "key": song["key"],
        "line": song["line"],
        "title": song["title"],
        "artist": song["artist"],
        "verdict": PENDING,
        "score": None,
        "match": None,
        "alternatives": [],
        "added": False,
        "error": "",
    }


class Project:
    """
    Everything about one import, stored in state.json in the list's progress folder.
    results.csv is a human-readable export, rewritten on every save.

    While a job runs, saves are batched (save(force=False)): at most one every
    SAVE_INTERVAL seconds, and never more than ~10% of the time spent writing.
    """

    def __init__(self, workdir: Path):
        self.workdir = Path(workdir)
        self.state_path = self.workdir / STATE_FILE
        self.results_path = self.workdir / RESULTS_FILE
        self.lock = threading.RLock()
        self._save_lock = threading.Lock()
        self.playlist = {"id": "", "name": "", "description": ""}
        self.songs: dict[str, dict] = {}
        self.listeners: list[Callable[[str | None], None]] = []
        self._dirty = False
        self._last_save = 0.0
        self._save_cost = 0.0
        self.load()

    # ---------------- change notifications ----------------

    def _changed(self, key: str | None) -> None:
        """key=None means "the playlist changed"."""
        self._dirty = True
        for fn in list(self.listeners):
            try:
                fn(key)
            except Exception:
                pass

    # ---------------- load / save ----------------

    def load(self) -> None:
        with self.lock:
            if not self.state_path.exists():
                return
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("songs"), dict):
                raise ValueError(f"{self.state_path} is not a valid state file")
            self.playlist.update(data.get("playlist") or {})
            self.songs = data["songs"]
            for rec in self.songs.values():
                for k, v in new_record(rec).items():
                    rec.setdefault(k, v)

    def save(self, force: bool = True) -> bool:
        """Saves. With force=False it only saves if enough time has passed."""
        if not force:
            if not self._dirty:
                return False
            wait = max(SAVE_INTERVAL, self._save_cost * 10)
            if time.monotonic() - self._last_save < wait:
                return False

        with self._save_lock:
            started = time.monotonic()
            with self.lock:
                data = {"version": STATE_VERSION, "playlist": self.playlist, "songs": self.songs}
                text = json.dumps(data, ensure_ascii=False, indent=1)
                rows = self._csv_rows()
                self._dirty = False
            atomic_write_text(self.state_path, text)

            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=CSV_FIELDS)
            writer.writeheader()
            writer.writerows({k: csv_safe(v) for k, v in row.items()} for row in rows)
            atomic_write_text(self.results_path, buf.getvalue())

            self._last_save = time.monotonic()
            self._save_cost = self._last_save - started
        return True

    def _csv_rows(self) -> list[dict]:
        rows = []
        for index, rec in enumerate(self.ordered()):
            match = rec.get("match") or {}
            verdict = rec["verdict"]
            if verdict == PENDING:
                continue
            if match.get("video_id"):
                status = "found"
            elif verdict == ERROR:
                status = "error"
            else:
                status = "not found"
            rows.append({
                "index": index,
                "line": rec["line"],
                "title": rec["title"],
                "artist": rec["artist"],
                "status": status,
                "score": "" if rec.get("score") is None else rec["score"],
                "classification": verdict,
                "matched_title": match.get("title", ""),
                "matched_artist": match.get("artist", ""),
                "video_id": match.get("video_id", ""),
                "url": watch_url(match["video_id"]) if match.get("video_id") else "",
                "added": "yes" if rec.get("added") else "",
            })
        return rows

    # ---------------- reading songs ----------------

    def sync(self, songs: list[dict]) -> list[dict]:
        """Aligns the state with the input list. Returns the records in list order."""
        with self.lock:
            records = []
            for song in songs:
                rec = self.songs.get(song["key"])
                if rec is None:
                    rec = new_record(song)
                    self.songs[song["key"]] = rec
                    self._dirty = True
                elif (rec["line"], rec["title"], rec["artist"]) != (
                        song["line"], song["title"], song["artist"]):
                    rec["line"] = song["line"]
                    rec["title"] = song["title"]
                    rec["artist"] = song["artist"]
                    self._dirty = True
                records.append(rec)
            return records

    def ensure(self, song: dict) -> None:
        with self.lock:
            if song["key"] not in self.songs:
                self.sync([song])

    def ordered(self, songs: list[dict] | None = None) -> list[dict]:
        with self.lock:
            if songs is not None:
                return [self.songs[s["key"]] for s in songs if s["key"] in self.songs]
            return sorted(self.songs.values(), key=lambda r: (r["line"], r["key"]))

    def get(self, key: str) -> dict:
        with self.lock:
            return copy.deepcopy(self.songs[key])

    def snapshot(self, songs: list[dict] | None = None) -> list[dict]:
        with self.lock:
            return copy.deepcopy(self.ordered(songs))

    def counts(self, songs: list[dict] | None = None) -> Counter:
        with self.lock:
            records = self.ordered(songs)
            c = Counter(r["verdict"] for r in records)
            c["added"] = sum(1 for r in records if r.get("added"))
            c["total"] = len(records)
            return c

    # ---------------- changes ----------------

    def set_search_result(self, key: str, candidates: list[dict]) -> str:
        with self.lock:
            rec = self.songs[key]
            rec["alternatives"] = candidates[:MAX_ALTERNATIVES]
            rec["error"] = ""
            if not candidates:
                rec.update(verdict=NOT_FOUND, score=None, match=None)
            else:
                best = candidates[0]
                rec.update(verdict=classify_score(best["score"]), score=best["score"], match=best)
            verdict = rec["verdict"]
        self._changed(key)
        return verdict

    def set_alternatives(self, key: str, candidates: list[dict]) -> None:
        with self.lock:
            self.songs[key]["alternatives"] = candidates[:max(MAX_ALTERNATIVES, 15)]
        self._changed(key)

    def set_error(self, key: str, message: str) -> None:
        with self.lock:
            self.songs[key].update(verdict=ERROR, error=message)
        self._changed(key)

    def choose(self, key: str, candidate: dict) -> None:
        """Manual pick: the song will be added."""
        with self.lock:
            rec = self.songs[key]
            rec.update(verdict=MANUAL, match=candidate, score=candidate.get("score"))
            if not any(a.get("video_id") == candidate.get("video_id") for a in rec["alternatives"]):
                rec["alternatives"].insert(0, candidate)
        self._changed(key)

    def accept(self, key: str) -> None:
        with self.lock:
            rec = self.songs[key]
            if rec.get("match"):
                rec["verdict"] = MANUAL
        self._changed(key)

    def reject(self, key: str) -> None:
        with self.lock:
            self.songs[key]["verdict"] = SKIPPED
        self._changed(key)

    def reset(self, key: str) -> None:
        """Puts the song back in the queue: it will be searched again."""
        with self.lock:
            self.songs[key].update(verdict=PENDING, score=None, match=None,
                                   alternatives=[], error="")
        self._changed(key)

    def mark_added(self, key: str) -> None:
        with self.lock:
            self.songs[key]["added"] = True
        self._changed(key)

    def set_playlist(self, playlist_id: str, name: str, description: str) -> None:
        with self.lock:
            self.playlist = {"id": playlist_id, "name": name, "description": description}
        self._changed(None)

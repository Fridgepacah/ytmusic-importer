"""Reading the song list (a text file of "Artist - Title" lines, or a CSV)."""

from __future__ import annotations

import csv
import io
import os
import re
import tempfile
import unicodedata
from pathlib import Path
from typing import Callable

LogFn = Callable[..., None]


def print_log(msg: str = "", level: str = "info") -> None:
    print(msg, flush=True)


def quiet_log(msg: str = "", level: str = "info") -> None:
    pass


_SEPARATORS = (" - ", " – ", " — ")
_WS_RE = re.compile(r"\s+")
_LINES_RE = re.compile(r"\r\n|\r|\n")

# Accepted CSV header names (case-insensitive). The Italian aliases are kept
# so CSV files with Italian headers keep working.
CSV_TITLE_COLUMNS = ["title", "track name", "track", "song", "name"]
CSV_ARTIST_COLUMNS = ["artist", "artist name(s)", "artists", "artist name"]


def parse_line(line: str) -> tuple[str, str] | None:
    """
    "Artist - Title" -> (title, artist).
    Splits on the last separator, so artists with " - " in their name work.
    En/em dashes are accepted too. Lines starting with # are comments.
    """
    line = line.strip()
    if not line or line.startswith("#"):
        return None

    best, sep_len = -1, 0
    for sep in _SEPARATORS:
        pos = line.rfind(sep)
        if pos > best:
            best, sep_len = pos, len(sep)
    if best < 0:
        return None

    artist = line[:best].strip()
    title = line[best + sep_len:].strip()
    if not title or not artist:
        return None
    return title, artist


def make_key(artist: str, title: str) -> str:
    """Stable song key: does not depend on the position in the list."""
    def clean(s):
        return _WS_RE.sub(" ", unicodedata.normalize("NFKC", s or "").strip().lower())
    return f"{clean(artist)} - {clean(title)}"


def _pick_column(fieldnames: list[str], wanted: list[str]) -> str | None:
    lookup = {(f or "").strip().lower(): f for f in fieldnames}
    for name in wanted:
        if name in lookup:
            return lookup[name]
    return None


def parse_songs(text: str, is_csv: bool = False, log: LogFn = print_log) -> list[dict]:
    """Parses a song list given as a string."""
    songs: list[dict] = []
    seen: set[str] = set()

    def push(line_no, title, artist):
        key = make_key(artist, title)
        if key in seen:
            log(f"Warning: line {line_no} is a duplicate, skipped: {artist} - {title}", level="warn")
            return
        seen.add(key)
        songs.append({"line": line_no, "title": title, "artist": artist, "key": key})

    if text.startswith("﻿"):
        text = text[1:]

    if is_csv:
        reader = csv.DictReader(io.StringIO(text, newline=""))
        fields = reader.fieldnames or []
        t_col = _pick_column(fields, CSV_TITLE_COLUMNS)
        a_col = _pick_column(fields, CSV_ARTIST_COLUMNS)
        if not t_col or not a_col:
            raise ValueError(
                "Unrecognized CSV: it needs a title column "
                f"({', '.join(CSV_TITLE_COLUMNS)}) and an artist column "
                f"({', '.join(CSV_ARTIST_COLUMNS)}). Found: {fields}")
        for line_no, row in enumerate(reader, 2):
            title = (row.get(t_col) or "").strip()
            artist = (row.get(a_col) or "").strip()
            if title and artist:
                push(line_no, title, artist)
            elif title or artist:
                log(f"Warning: line {line_no} skipped: title or artist missing", level="warn")
    else:
        # Only \n, \r\n and \r (splitlines() would also split on \f,  ...)
        for line_no, line in enumerate(_LINES_RE.split(text), 1):
            parsed = parse_line(line)
            if parsed is None:
                if line.strip() and not line.strip().startswith("#"):
                    log(f"Warning: line {line_no} skipped (no ' - ' separator): {line.strip()}",
                        level="warn")
                continue
            push(line_no, *parsed)

    return songs


def load_songs(path: Path, log: LogFn = print_log) -> list[dict]:
    """Reads list.txt ("Artist - Title" lines) or a .csv with headers."""
    path = Path(path)
    text = path.read_text(encoding="utf-8-sig")
    return parse_songs(text, is_csv=path.suffix.lower() == ".csv", log=log)


def atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    """
    Writes to a temporary file, then renames it: a crash can never leave a
    half-written file. The temporary file is created with 0600 permissions;
    `mode` sets the final permissions (default: the usual 0644-ish umask).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        if mode is None:
            umask = os.umask(0)
            os.umask(umask)
            mode = 0o666 & ~umask
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

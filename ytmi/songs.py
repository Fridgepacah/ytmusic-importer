"""
Reading song lists.

Supported files (the type is detected from the extension and the content):

* plain text and Markdown: one "Artist - Title" per line; list markers
  ("- ", "* ", "1. ", "- [ ] "), Markdown links and bold/italic are ignored,
  Markdown tables with Title/Artist columns work too
* CSV / TSV with a header row (Exportify, TuneMyMusic, Soundiiz, the Apple
  Music app's "Export Playlist" text file, spreadsheets...)
* M3U / M3U8 playlists (#EXTINF lines, or "Artist - Title.mp3" file names)
* XSPF playlists (VLC)

Text encodings: UTF-8, UTF-16 (with or without BOM) and Windows-1252.
"""

from __future__ import annotations

import codecs
import csv
import io
import os
import re
import tempfile
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import unquote, urlparse

from .constants import PROJECT_SUFFIX

LogFn = Callable[..., None]


def print_log(msg: str = "", level: str = "info") -> None:
    print(msg, flush=True)


def quiet_log(msg: str = "", level: str = "info") -> None:
    pass


def _read_umask() -> int:
    mask = os.umask(0o022)
    os.umask(mask)
    return mask


# Read once while the program starts: changing the umask later, even briefly,
# would affect files and folders that other threads create at that moment.
_UMASK = _read_umask()

# Extension -> what people call it
SONG_FILE_TYPES = {
    ".txt": "text", ".text": "text", ".md": "Markdown", ".markdown": "Markdown",
    ".csv": "CSV", ".tsv": "TSV", ".m3u": "M3U playlist", ".m3u8": "M3U playlist",
    ".xspf": "XSPF playlist",
}
# Files that are never song lists, even with a matching extension
NOT_SONG_LISTS = {"readme", "license", "licence", "changelog", "contributing",
                  "results", "links"}
MAX_FILE_SIZE = 10 * 1024 * 1024

_SEPARATORS = (" - ", " – ", " — ")
_WS_RE = re.compile(r"\s+")
_LINES_RE = re.compile(r"\r\n|\r|\n")
_MARKER_RE = re.compile(r"^(?:[-*+•·]\s+|\d{1,4}[.)]\s+|\[[ xX]\]\s+)+")
_MD_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_MD_EMPHASIS_RE = re.compile(r"(\*\*|__|`)")
_MD_TABLE_SEP_RE = re.compile(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?$")
_TRACK_NO_RE = re.compile(r"^\d{1,3}$")

# Accepted column names (case-insensitive)
TITLE_COLUMNS = ["title", "track name", "track", "song", "name", "song name", "song title",
                 "track title"]
ARTIST_COLUMNS = ["artist", "artist name(s)", "artists", "artist name", "artist(s)",
                  "performer", "creator"]


@dataclass
class SongFile:
    """A song list read from disk."""
    path: Path
    songs: list[dict]
    kind: str            # lines | table | m3u | xspf
    encoding: str
    warnings: list[str] = field(default_factory=list)

    @property
    def editable(self) -> bool:
        """Only plain lists can be edited as text in the interface."""
        return self.kind == "lines" and self.encoding in ("utf-8", "utf-8-sig")


# ============================================================
# Single lines
# ============================================================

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


def pretty_name(path: Path | str) -> str:
    """A playlist name from a file name: "summer_hits.txt" -> "Summer hits"."""
    stem = _WS_RE.sub(" ", Path(path).stem.replace("_", " ")).strip()
    return stem[:1].upper() + stem[1:] if stem.islower() else stem


# ============================================================
# Decoding
# ============================================================

def decode_bytes(data: bytes) -> tuple[str, str]:
    """Bytes -> (text, encoding). Handles BOMs, UTF-16 without BOM and legacy files."""
    for bom, enc in ((codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF32_LE, "utf-32"),
                     (codecs.BOM_UTF32_BE, "utf-32"), (codecs.BOM_UTF16_LE, "utf-16"),
                     (codecs.BOM_UTF16_BE, "utf-16")):
        if data.startswith(bom):
            return data.decode(enc, errors="replace"), enc
    sample = data[:4000]
    if len(sample) >= 4:
        # UTF-16 without BOM: every other byte of ASCII text is zero
        if sample[1::2].count(0) > len(sample) // 4:
            return data.decode("utf-16-le", errors="replace"), "utf-16-le"
        if sample[0::2].count(0) > len(sample) // 4:
            return data.decode("utf-16-be", errors="replace"), "utf-16-be"
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace"), "cp1252"


# ============================================================
# Parsing
# ============================================================

class _Collector:
    def __init__(self, log: LogFn):
        self.songs: list[dict] = []
        self.seen: set[str] = set()
        self.log = log
        self.warnings: list[str] = []

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)
        self.log(f"Warning: {msg}", level="warn")

    def push(self, line_no: int, title: str, artist: str) -> None:
        title, artist = (title or "").strip(), (artist or "").strip()
        if not title or not artist:
            self.warn(f"line {line_no} skipped: title or artist missing")
            return
        key = make_key(artist, title)
        if key in self.seen:
            self.warn(f"line {line_no} is a duplicate, skipped: {artist} - {title}")
            return
        self.seen.add(key)
        self.songs.append({"line": line_no, "title": title, "artist": artist, "key": key})


def _pick_column(header: list[str], wanted: list[str]) -> int | None:
    lookup: dict[str, int] = {}
    for i, name in enumerate(header):
        lookup.setdefault((name or "").strip().lower(), i)
    for name in wanted:
        if name in lookup:
            return lookup[name]
    return None


def _table_columns(header: list[str]) -> tuple[int, int] | None:
    t, a = _pick_column(header, TITLE_COLUMNS), _pick_column(header, ARTIST_COLUMNS)
    return (t, a) if t is not None and a is not None else None


def _first_line(text: str) -> str:
    for line in _LINES_RE.split(text):
        if line.strip():
            return line
    return ""


def _table_delimiter(text: str, ext: str) -> str | None:
    """The delimiter that turns the first line into a header with title and artist columns."""
    first = _first_line(text)
    if first.lstrip().startswith("|"):
        return None             # a Markdown table, handled with the text lines
    for d in (["\t"] if ext == ".tsv" else ["\t", ",", ";"]):
        if d in first:
            header = next(csv.reader([first], delimiter=d), [])
            if _table_columns(header):
                return d
    return None


def _unguard(cell: str) -> str:
    """Removes the apostrophe that csv_safe() adds in front of =, +, - and @."""
    return cell[1:] if len(cell) > 1 and cell[0] == "'" and cell[1] in "=+-@" else cell


def csv_safe(value) -> str:
    """
    A spreadsheet cell that can't run as a formula: text from YouTube or
    Spotify starting with =, +, - or @ gets an apostrophe in front of it.
    """
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _parse_table(text: str, delimiter: str, out: _Collector) -> None:
    rows = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    header = next(rows, [])
    cols = _table_columns(header)
    if not cols:
        raise ValueError(
            "Unrecognized table: it needs a title column "
            f"({', '.join(TITLE_COLUMNS)}) and an artist column "
            f"({', '.join(ARTIST_COLUMNS)}). Found: {header}")
    t, a = cols
    for line_no, row in enumerate(rows, 2):
        if not any(cell.strip() for cell in row):
            continue
        out.push(line_no, _unguard(row[t]) if t < len(row) else "",
                 _unguard(row[a]) if a < len(row) else "")


def _clean_md(text: str) -> str:
    text = _MD_LINK_RE.sub(r"\1", text)
    return _MD_EMPHASIS_RE.sub("", text).strip()


def _md_cells(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [_clean_md(c) for c in line.split("|")]


def _parse_lines(text: str, ext: str, out: _Collector) -> None:
    markdown = ext in (".md", ".markdown")
    lines = _LINES_RE.split(text)
    # A Markdown file that uses list items: only list items (and quotes) are
    # songs, the other lines are prose. Without list items, every line counts.
    only_items = markdown and any(_MARKER_RE.match(l.strip().lstrip(">").strip())
                                  for l in lines)
    in_code = False
    table: tuple[int, int] | None = None     # columns of the Markdown table being read
    i = 0
    while i < len(lines):
        line_no, raw = i + 1, lines[i]
        i += 1
        s = raw.strip()
        if s.startswith("```") or s.startswith("~~~"):
            in_code = not in_code
            continue
        if in_code:
            continue

        # Markdown table: header row, separator row, then data rows
        if s.startswith("|"):
            if table is not None:
                t, a = table
                cells = _md_cells(s)
                if 0 <= t < len(cells) and 0 <= a < len(cells):
                    out.push(line_no, cells[t], cells[a])
                continue
            if i < len(lines) and _MD_TABLE_SEP_RE.match(lines[i].strip()):
                i += 1                       # skip the separator row
                table = _table_columns(_md_cells(s))
                if table is None:
                    table = (-1, -1)         # a table of something else: ignore its rows
                    out.warn(f"line {line_no}: table without Title and Artist columns, skipped")
                continue
        table = None

        if not s or s.startswith("#") or s in ("---", "***", "___"):
            continue
        quoted = s.startswith(">")
        s = s.lstrip(">").strip()
        had_marker = bool(_MARKER_RE.match(s)) or quoted
        s = _MARKER_RE.sub("", s)
        if only_items and not had_marker:
            continue
        if markdown or had_marker:
            s = _clean_md(s)
        parsed = parse_line(s)
        if parsed is None:
            if not markdown or had_marker:
                out.warn(f"line {line_no} skipped (no ' - ' separator): {raw.strip()}")
            continue
        out.push(line_no, *parsed)


def _extinf_info(line: str) -> str:
    """'#EXTINF:215 tvg="a,b",Artist - Title' -> 'Artist - Title'."""
    quoted = False
    for pos, ch in enumerate(line):
        if ch == '"':
            quoted = not quoted
        elif ch == "," and not quoted:
            return line[pos + 1:].strip()
    return ""


def _song_from_path(entry: str) -> tuple[str, str] | None:
    """'Music/01 - Artist - Title.mp3' or a URL -> (title, artist)."""
    if not entry:
        return None
    if "://" in entry:
        entry = urlparse(entry).path
    stem = Path(unquote(entry.replace("\\", "/"))).stem
    parsed = parse_line(stem)
    if parsed and stem.count(" - ") >= 2 and _TRACK_NO_RE.match(stem.split(" - ", 1)[0].strip()):
        parsed = parse_line(stem.split(" - ", 1)[1])     # "01 - Artist - Title"
    return parsed


def _parse_m3u(text: str, out: _Collector) -> None:
    pending: tuple[int, str] | None = None
    for line_no, raw in enumerate(_LINES_RE.split(text), 1):
        s = raw.strip()
        if not s:
            continue
        if s.upper().startswith("#EXTINF:"):
            pending = (line_no, _extinf_info(s))
            continue
        if s.startswith("#"):
            continue
        # A media entry: use its #EXTINF info, or else the file name
        info_line, info = pending or (line_no, "")
        pending = None
        parsed = (parse_line(info) if info else None) or _song_from_path(s)
        if parsed is None:
            out.warn(f"line {info_line} skipped: no 'Artist - Title' in {info or s}")
            continue
        out.push(info_line, *parsed)


def _parse_xspf(text: str, out: _Collector) -> None:
    import xml.etree.ElementTree as ET
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise ValueError("XSPF files with a DOCTYPE are not supported.")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise ValueError(f"Not a valid XSPF playlist: {e}") from e

    def local(tag) -> str:
        return str(tag).rsplit("}", 1)[-1]

    tracks = [el for el in root.iter() if local(el.tag) == "track"]
    for n, track in enumerate(tracks, 1):
        fields = {local(child.tag): (child.text or "").strip() for child in track}
        title, artist = fields.get("title", ""), fields.get("creator", "")
        if not (title and artist):
            parsed = _song_from_path(fields.get("location", ""))
            if parsed:
                title, artist = title or parsed[0], artist or parsed[1]
        out.push(n, title, artist)


def detect_kind(text: str, name: str = "") -> tuple[str, str | None]:
    """(kind, table delimiter) for a file's content and name."""
    ext = Path(name).suffix.lower()
    head = text.lstrip()[:2000]
    if ext in (".m3u", ".m3u8") or head.upper().startswith("#EXTM3U"):
        return "m3u", None
    if ext == ".xspf" or (head.startswith("<") and "xspf.org" in head):
        return "xspf", None
    delimiter = _table_delimiter(text, ext)
    if delimiter:
        return "table", delimiter
    if ext in (".csv", ".tsv"):
        return "table", "\t" if ext == ".tsv" else ","
    return "lines", None


def _parse(text: str, name: str, log: LogFn) -> tuple[list[dict], str, list[str]]:
    if text.startswith("﻿"):
        text = text[1:]
    out = _Collector(log)
    kind, delimiter = detect_kind(text, name)
    if kind == "table":
        _parse_table(text, delimiter or ",", out)
    elif kind == "m3u":
        _parse_m3u(text, out)
    elif kind == "xspf":
        _parse_xspf(text, out)
    else:
        _parse_lines(text, Path(name).suffix.lower(), out)
    return out.songs, kind, out.warnings


def parse_songs(text: str, name: str = "", log: LogFn = print_log) -> list[dict]:
    """Parses a song list given as text. `name` (the file name) helps detect the type."""
    return _parse(text, name, log)[0]


def read_song_file(path: Path, log: LogFn = print_log) -> SongFile:
    path = Path(path)
    if path.stat().st_size > MAX_FILE_SIZE:
        raise ValueError(f"{path.name} is too large for a song list.")
    text, encoding = decode_bytes(path.read_bytes())
    songs, kind, warnings = _parse(text, path.name, log)
    return SongFile(path, songs, kind, encoding, warnings)


def load_songs(path: Path, log: LogFn = print_log) -> list[dict]:
    """Reads a song list in any supported format."""
    return read_song_file(path, log).songs


# ============================================================
# Finding song lists
# ============================================================

def is_song_file(path: Path) -> bool:
    path = Path(path)
    stem = path.stem.lower()
    return (path.suffix.lower() in SONG_FILE_TYPES and not path.name.startswith(".")
            and stem not in NOT_SONG_LISTS and not stem.startswith("requirements"))


def find_song_files(folder: Path) -> list[Path]:
    """The song lists in a folder (not in sub-folders), sorted by name."""
    try:
        entries = [p for p in Path(folder).iterdir() if p.is_file() and is_song_file(p)]
    except OSError:
        return []
    return sorted(entries, key=lambda p: p.name.lower())


def pick_song_file(folder: Path) -> tuple[Path | None, list[Path]]:
    """
    The song list to use when only a folder is known: the only list there,
    else list.txt. Returns (choice or None, all candidates).
    """
    files = find_song_files(folder)
    if len(files) == 1:
        return files[0], files
    for f in files:
        if f.name.lower() == "list.txt":
            return f, files
    return None, files


def project_dir(list_path: Path) -> Path:
    """Where a song list keeps its progress: rock.txt -> rock.txt.ytmusic/"""
    list_path = Path(list_path)
    return list_path.with_name(list_path.name + PROJECT_SUFFIX)


def unique_path(path: Path) -> Path:
    """path, or "name (2).ext", "name (3).ext"... if it already exists."""
    path = Path(path)
    if not path.exists():
        return path
    for n in range(2, 1000):
        candidate = path.with_name(f"{path.stem} ({n}){path.suffix}")
        if not candidate.exists():
            return candidate
    raise OSError(f"Too many files named like {path.name}")


# ============================================================
# Writing
# ============================================================

def atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode)


def atomic_write_bytes(path: Path, data: bytes, mode: int | None = None) -> None:
    """
    Writes to a temporary file, then renames it: a crash can never leave a
    half-written file. The temporary file is created with 0600 permissions;
    `mode` sets the final permissions (default: the usual 0644-ish umask).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if mode is None:
            mode = 0o666 & ~_UMASK
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

"""
Turning a Spotify data export into song lists.

Spotify lets you download your own data (Account → Privacy settings →
"Download your data", the "Account data" package). The zip it sends holds
your playlists (Playlist1.json, Playlist2.json...) and your saved songs
(YourLibrary.json). This module reads that zip, a folder unpacked from it, or
one of its JSON files, and writes one list per playlist that the importer
can use straight away.

Only files you downloaded yourself are read: nothing is fetched from
Spotify. The lists are written as CSV (Artist, Title, Album), because
Spotify titles often contain " - " ("Song - Remastered 2011"), which a plain
"Artist - Title" line could not tell apart from the separator.
"""

from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote_plus

from .songs import atomic_write_text, csv_safe, unique_path

MAX_EXPORT_SIZE = 25 * 1024 * 1024        # the zip, or a single JSON file
MAX_MEMBER_SIZE = 50 * 1024 * 1024        # one JSON file inside the zip, unpacked
MAX_TOTAL_SIZE = 200 * 1024 * 1024        # all of them together
LIKED_SONGS = "Liked songs"

_TITLE_KEYS = ("trackName", "track", "title", "name", "songName")
_ARTIST_KEYS = ("artistName", "artist", "artists", "creator", "performer")
_ALBUM_KEYS = ("albumName", "album")
_UNSAFE_NAME_RE = re.compile(r'[\x00-\x1f<>:"/\\|?*]+')


class ExportError(ValueError):
    pass


@dataclass
class Playlist:
    name: str
    tracks: list[tuple[str, str, str]] = field(default_factory=list)   # (artist, title, album)
    skipped: int = 0          # podcast episodes, audiobooks, entries without a name

    def summary(self) -> dict:
        return {"name": self.name, "songs": len(self.tracks), "skipped": self.skipped}


# ============================================================
# Reading
# ============================================================

def _text(value) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return _text(value.get("name"))
    if isinstance(value, list):                     # several artists
        return ", ".join(t for t in (_text(v) for v in value) if t)
    return ""


def _pick(obj: dict, keys) -> str:
    for k in keys:
        if k in obj:
            text = _text(obj[k])
            if text:
                return text
    return ""


def _local_track(uri: str) -> tuple[str, str, str] | None:
    """'spotify:local:Artist:Album:Title:215' (URL-encoded) -> (artist, title, album)."""
    parts = (uri or "").split(":")
    if len(parts) < 5 or parts[1] != "local":
        return None
    artist, album, title = (unquote_plus(p).strip() for p in parts[2:5])
    return (artist, title, album) if artist and title else None


def _track_of(item) -> tuple[str, str, str] | None:
    """One playlist entry -> (artist, title, album), or None if it is not a song."""
    if not isinstance(item, dict):
        return None
    track = item.get("track")
    if isinstance(track, dict):
        item = track
    elif item.get("localTrack"):
        local = item["localTrack"]
        return _local_track(local.get("uri", "") if isinstance(local, dict) else str(local))
    elif any(item.get(k) for k in ("episode", "audiobook", "show")):
        return None
    title, artist = _pick(item, _TITLE_KEYS), _pick(item, _ARTIST_KEYS)
    if not (title and artist):
        uri = str(item.get("trackUri") or item.get("uri") or "")
        return _local_track(uri)
    return artist, title, _pick(item, _ALBUM_KEYS)


def _playlists_from_json(data, source: str) -> list[Playlist]:
    found: list[Playlist] = []
    if isinstance(data, dict) and isinstance(data.get("playlists"), list):
        for n, pl in enumerate(data["playlists"], 1):
            if not isinstance(pl, dict):
                continue
            playlist = Playlist(_text(pl.get("name")) or f"Playlist {n}")
            for item in pl.get("items") or pl.get("tracks") or []:
                t = _track_of(item)
                if t:
                    playlist.tracks.append(t)
                else:
                    playlist.skipped += 1
            found.append(playlist)
    elif isinstance(data, dict) and isinstance(data.get("tracks"), list):
        # YourLibrary.json: the songs you saved ("Liked songs")
        playlist = Playlist(LIKED_SONGS)
        for item in data["tracks"]:
            t = _track_of(item)
            if t:
                playlist.tracks.append(t)
            else:
                playlist.skipped += 1
        if playlist.tracks:
            found.append(playlist)
    return found


def _is_wanted(name: str) -> bool:
    base = Path(name).name.lower()
    return base.endswith(".json") and (base.startswith("playlist") or base == "yourlibrary.json")


def _load_json(raw: bytes, name: str):
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as e:
        raise ExportError(f"{name} is not a valid JSON file.") from e


def _natural(name: str):
    """Playlist2.json before Playlist10.json."""
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", name)]


def read_export_bytes(data: bytes, name: str) -> list[Playlist]:
    """Playlists from a downloaded export: the .zip, or one of its .json files."""
    if len(data) > MAX_EXPORT_SIZE:
        raise ExportError("That file is too large for a Spotify account data export.")
    if data[:4] == b"PK\x03\x04":
        return _read_zip(data)
    if Path(name).suffix.lower() != ".json":
        raise ExportError("Choose the .zip Spotify sent you, or a Playlist or YourLibrary .json from it.")
    return _check(_playlists_from_json(_load_json(data, name), name))


def _read_zip(data: bytes) -> list[Playlist]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise ExportError("That zip file is damaged.") from e
    playlists: list[Playlist] = []
    library: list[Playlist] = []
    with archive:
        members = [m for m in archive.infolist() if not m.is_dir() and _is_wanted(m.filename)]
        if not members and any("streaminghistory" in m.filename.lower().replace(" ", "")
                               for m in archive.infolist()):
            raise ExportError("This export only has your listening history. Request the "
                              "\"Account data\" package from Spotify: it has your playlists.")
        if sum(m.file_size for m in members) > MAX_TOTAL_SIZE:
            raise ExportError("That zip is too large for a Spotify account data export.")
        for m in sorted(members, key=lambda m: _natural(m.filename)):
            if m.file_size > MAX_MEMBER_SIZE:
                raise ExportError(f"{Path(m.filename).name} is too large.")
            # Read in memory, never extracted: paths inside the zip don't matter
            parsed = _playlists_from_json(_load_json(archive.read(m), m.filename), m.filename)
            (library if Path(m.filename).name.lower() == "yourlibrary.json" else playlists).extend(parsed)
    return _check(library + playlists)


def read_export(path: Path) -> list[Playlist]:
    """Playlists from a downloaded export: a .zip, a folder unpacked from it, or a .json."""
    path = Path(path).expanduser()
    if path.is_dir():
        files = sorted((p for p in path.rglob("*.json") if _is_wanted(p.name)),
                       key=lambda p: (p.name.lower() != "yourlibrary.json", _natural(p.name)))
        if not files:
            raise ExportError(f"No Playlist or YourLibrary .json files in {path}.")
        found: list[Playlist] = []
        for f in files:
            if f.stat().st_size > MAX_MEMBER_SIZE:
                raise ExportError(f"{f.name} is too large.")
            found += _playlists_from_json(_load_json(f.read_bytes(), f.name), f.name)
        return _check(found)
    if path.stat().st_size > MAX_EXPORT_SIZE:
        raise ExportError("That file is too large for a Spotify account data export.")
    return read_export_bytes(path.read_bytes(), path.name)


def _check(playlists: list[Playlist]) -> list[Playlist]:
    if not playlists:
        raise ExportError("No playlists found. Is this Spotify's \"Account data\" export?")
    return playlists


# ============================================================
# Writing
# ============================================================

def safe_file_name(name: str) -> str:
    """A playlist name usable as a file name on every system."""
    name = _UNSAFE_NAME_RE.sub(" ", name).strip().strip(".").strip()
    name = re.sub(r"\s+", " ", name)[:80].strip()
    if not name or name.upper() in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(r"(?i)(com|lpt)\d", name):
        name = f"Playlist {name}".strip()
    return name


def to_csv(playlist: Playlist) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["Artist", "Title", "Album"])
    writer.writerows([csv_safe(c) for c in row] for row in playlist.tracks)
    return out.getvalue()


def write_lists(playlists: list[Playlist], folder: Path) -> list[Path]:
    """Writes one CSV per playlist into folder; never overwrites an existing file."""
    folder = Path(folder).expanduser()
    written = []
    for pl in playlists:
        if not pl.tracks:
            continue
        text = to_csv(pl)
        target = folder / f"{safe_file_name(pl.name)}.csv"
        try:
            same = target.read_text(encoding="utf-8") == text      # converted before
        except OSError:
            same = False
        if not same:
            target = unique_path(target)
            atomic_write_text(target, text)
        written.append(target)
    return written
